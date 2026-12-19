# 日誌沙盒（本機上傳驗證工具）設計

**狀態（2026-12-19）**：兩個頁籤都做好了，`python -m tools.sandbox [--llm config.yaml]`。頁籤一（Ontology 快照驗證）見第 11 節，頁籤二（事故重播）見第 12 節：實作與設計不同的地方、驗證狀態都寫在那兩節。

拿到現場的日誌檔，不用架 Grafana、VictoriaLogs、Elasticsearch，在本機網頁上傳就能看到：

1. **Ontology 快照**切出了什麼（服務、主機、業務鍵、`hosted_on`／`shared_key`／`access_log` 邊、欄位缺口）
2. **事故分析**會拿到什麼證據，以及（選擇性）LLM 會怎麼說

要解決的痛點：第 4～5 步合併後要「拿現場日誌人工核對快照」，現在得先把日誌倒進 VictoriaLogs 或 ES、起容器才看得到。

---

## 1. 三條界線

| 界線 | 做法 |
| --- | --- |
| **跟正式環境完全隔開** | 放 `tools/sandbox/`，自己啟動（`python -m tools.sandbox`），只綁 `127.0.0.1`。不讀 `config.yaml` 的 `database.url`，資料庫是暫存的 SQLite，程式結束就刪。不建 `outputs.Outputs`、不寫註記 |
| **不發任何網路請求**（除非打開 LLM） | 給 `Grafana` 的 transport 是沙盒自己的處理器：只回 LogsQL 查詢，**其他路徑一律回 400**（註記、指標、Trace 都是）。就算哪天程式多了一個出口，沙盒也是結構上送不出去，而不是靠記得不呼叫 |
| **同一套邏輯，不重寫** | 用 `src/logs.py` 原本的 `VictoriaLogs` 類別＋`src/snapshot.run`＋`src/evidence.collect_evidence`＋`src/rca.analyze_full`。沙盒只負責「把檔案變成資料列」和「把結果畫出來」 |

## 2. 關鍵決定：不做 InMemoryLogStore，改用「假的 VictoriaLogs」

原本的想法是寫一個記憶體版的 `LogStore`。**不建議**，因為那等於第三套查詢語意（VictoriaLogs、Elasticsearch 之外再一套），
`sample`、`count_values`、`search_errors`、`error_profile`… 每個方法都要重寫，跟正式的結果會慢慢對不上，又沒有東西把關。

repo 裡已經有更好的東西：`tests/logsql.py` 是一個小型的 LogsQL 解譯器，**只懂 aiops-lite 會送的那幾種查詢**，
而且 `tests/test_grafana.py` 的「假的跟真的答案一樣」測試逐條跟真的 VictoriaLogs 錄下來的回應比對。快照的測試也是用它跑的。

所以沙盒的組法是：

```
上傳的檔案 ──剖析──▶ 資料列（VictoriaLogs 的形狀：_time、_msg、欄位）
                         │
src.logs.VictoriaLogs ──▶ src.grafana.Grafana ──transport──▶ 沙盒處理器 ──▶ logsql.run(資料列, 查詢)
（正式的程式，一行不改）                                      （只接 /select/logsql/*，其餘 400）
```

要動的只有一件事：`tests/logsql.py` 搬到 `tools/sandbox/logsql.py`，測試改從那裡 import（CLAUDE.md 第 4 節那段一起改）。
「假的跟真的一樣」的把關照舊，沙盒自動受到同一個測試保護：程式改了查詢寫法，沒同步改解譯器，測試就會壞。

## 3. 剖析上傳的檔案

用 `src/ontology.py` 現有的剖析（`log_inventory` 已經在用）：`read_jsonl`（JSON lines）、`read_w3c`（IIS W3C）、`read_text`（純文字，多行合併成一筆）。
每份檔案在畫面上設定：

| 設定 | 說明 |
| --- | --- |
| 系統名稱 | 跟 `log_inventory --source 名稱=檔案` 一樣由人取；JSON 裡本來就有 `service.name` 的照用 |
| 欄位改名 | 例如 IIS 的 `c-ip → client.address`、`s-ip → host.ip`、`s-computername → host.name`。這是現場收集端（fluent-bit）該做的事，沙盒替它做；**預設值要跟 `deploy/fluent-bit/` 的範例一致**（IIS 的範例還沒有，見第 7 節） |
| 時區 | 純文字與 W3C 的時間常常沒寫時區；每份檔案選一個（預設 `+08:00`）。選錯，「同一段時間」就對不起來 |

剖析不出時間的行、整份都沒有 `host.name` 的系統，直接列成「欄位缺口」給人看（不補、不猜）。

## 4. 頁籤一｜Ontology 快照驗證（先做）

- 上傳 → 照資料的日期**每天跑一次 `snapshot.run`**（`now` ＝那天結束）。這樣多天的日誌就會跑出「候選 → 確立」，跟正式排程一樣。
- 畫面：
  - 每個系統：抽了幾筆、有沒有主機與 IP、有沒有 `client.address`
  - 候選業務鍵（欄位、值的樣式、從哪個系統來）
  - 學到的邊：沿用儀表板的寫法（同一對只一條、來源、候選／確立、n/m、共用鍵的樣式與兩端位置）
  - 存取日誌的對照：matched／self／ambiguous／no_owner
  - 欄位缺口：沒時間、沒主機、沒 IP、時間窗裡完全沒資料的系統
- 關係圖：一張簡單的 SVG（固定分欄排版）就好，不引入圖形函式庫。真的要好看，可以把暫存 SQLite 的三張表匯出，丟進儀表板。

## 5. 頁籤二｜事故分析沙盒

- 選「告警的系統」（可多選）與時間窗 → 組成告警（`grouping.Alert`，跟 `eval/run.py` 的做法一樣）→ `converge` → `collect_evidence`（`now` ＝時間窗結束）。
- 畫面：證據包的每一包（錯誤日誌、樣板、識別碼、時間線、關係…）＋`report.overview` 的「手上有什麼、缺什麼」。
  第 6 步做完後，`neighbors`、`absence` 會自動出現在證據包裡，沙盒不用改。
- **LLM 開關，預設關**：
  - 關：顯示「會送給 LLM 的完整內容」（`rca.build_prompt`），一個字都不送出。這本身就是隱私檢查：看得到原文到底有什麼。
  - 開：要啟動時加 `--llm`（從 `config.yaml` 讀 `llm` 那一段）才有這個按鈕；按下前顯示「會送到哪個主機」。結果顯示因果鏈、依據等級、註記預覽（`report` 排版，不寫進 Grafana）。
- 沒有 Trace、指標：那幾包照實是空的，`notes` 會寫原因，跟正式環境沒接那些來源時一樣。

## 6. 技術選擇（不加新依賴）

| 項目 | 選擇 | 原因 |
| --- | --- | --- |
| 網頁伺服器 | 標準函式庫 `http.server` | `src/server.py` 已經這樣用 |
| 上傳 | 前端用 `fetch` 一份檔案一個請求、直接送原文 | 不用解析 multipart（Python 3.13 拿掉了 `cgi`） |
| 畫面 | 一個 HTML 檔＋原生 JavaScript | 不需要建置流程 |
| 資料庫 | 暫存 SQLite（`src/db.py` 本來就支援） | 快照與 `relations_for` 原樣可用 |

檔案：`tools/sandbox/__main__.py`（啟動）、`server.py`（路由）、`load.py`（剖析與欄位改名）、`logsql.py`（從 tests 搬來）、`page.html`。
預估 400～600 行，`src/` 不用改。

## 7. 誠實的差異（畫面上也要寫）

沙盒的結果**接近但不等於**現場：

1. **欄位是沙盒剖析的**，不是現場 fluent-bit 收的。改名規則沒對齊，結果就會不一樣。
2. **只模擬 VictoriaLogs**。現場用 Elasticsearch 的話，訊息文字的比對方式（斷詞）會有些不同；`count_values` 在 ES 上的結果以 ES 為準。
3. **沒有 Trace、沒有指標**。service graph、呼叫鏈、指標走勢那幾包是空的。
4. **大小上限**：資料全在記憶體，每條查詢都要掃過全部資料列。先設一個總筆數上限（例如 50 萬筆，是成本上限、不是判斷門檻），實際跑得動多少要量過才知道。
5. **IIS 的欄位改名預設值**：`deploy/fluent-bit/` 還沒有 IIS 範例。沙盒的預設要等那份範例定下來再對齊，在那之前畫面上標「暫定」。

## 8. 排在第 6 步之前還是之後

**頁籤一排在第 6 步之前**。第 6 步要等「現場日誌核對快照」，而這正是頁籤一要做的事；沒有它，第 6 步會卡在架環境。

**頁籤二也可以在第 6 步之前做**，而且只做一次：它直接顯示 `collect_evidence` 的結果，第 6 步加的 `neighbors`、`absence` 會自動出現，
剛好拿來做第 6 步改前、改後的現場比對。不過它**不取代評估**：改提示詞、改證據的合併門檻照舊看 `eval/run.py`（CLAUDE.md 第 3 節）。

建議的順序：

1. 搬 `logsql.py`、做頁籤一 → 你拿現場日誌核對快照
2. 頁籤二（只產證據、LLM 開關）
3. 第 6 步

## 9. 五把尺

| 尺 | 結果 |
| --- | --- |
| 為 1 個特例改規則 | 沒有。沙盒不改任何判斷，只換資料來源 |
| 要別人配合改東西 | 沒有。欄位改名是在沙盒裡做，不要求現場先改 |
| 多了魔術數字 | 只有一個總筆數上限，是成本上限，不影響判斷 |
| 程式變複雜、效果沒變好 | `src/` 不動；多一個工具資料夾 |
| 半夜值班的人看得出差別 | 不是給值班的，是給導入的人：拿到日誌當場就知道 aiops-lite 會切出什麼、缺什麼欄位 |

## 10. 測試（`tests/test_sandbox.py`）

- 沙盒處理器對 LogsQL 以外的請求一律回 400（測試：註記、指標、Trace 的路徑都送不出去）。
- 同一批資料列：沙盒跑出的快照 ＝ 直接用 `tests/conftest.py` 的假 Grafana 跑出的快照（證明沒有另一套邏輯）。
- 三種格式各一份小樣本：剖析後的資料列形狀、時區換算、欄位改名。
- 「假的跟真的 VictoriaLogs 答案一樣」的既有測試照跑（解譯器搬家後改 import）。
- 網頁：經 HTTP 上傳、改設定重新剖析、跑快照；Host 不是本機（DNS rebinding）、Origin 是別的網站一律 403。

## 11. 頁籤一的實作（跟上面不同或多出來的）

| 項目 | 實作 |
| --- | --- |
| 欄位預覽 | 每份檔案上傳完先顯示：格式、編碼、時區、剖析幾筆收幾筆、時間範圍、四個統一欄位的涵蓋（`host.name 240/240`）、前 5 筆剖析後的欄位（`_time`（UTC）、`service.name`、`host.name`、`host.ip`、`client.address`、`_msg`）、其他欄位名稱。分得出是欄位沒切對還是 Ontology 沒學對 |
| 欄位缺口 | 每個系統：筆數、有資料的日期、三個欄位各有幾筆；缺 `host.name`（學不到主機）、缺 `host.ip`（別人的存取日誌對不回它）、缺 `client.address`（不是存取日誌就正常）照實列出 |
| 收不進來的 | 時間剖析不出來、沒有系統名稱的那一筆不收，照實數給人看；時區寫錯整份不讀、說原因。不猜 |
| 純文字日誌 | 只留 `_time`、`_msg` 與設定補上的欄位（跟現場 fluent-bit 沒有拆欄位時一樣）；訊息裡的 `key=值` 由 Ontology 自己從 `_msg` 拆，畫面上寫成「訊息裡的 lot_id=…」，跟結構化欄位分開講 |
| 剖析設定 | 系統名稱、格式、時區、欄位改名、每筆都補上的欄位（不蓋掉檔案裡本來有的）；改了按「重新剖析」，上一次的快照結果自動收掉 |
| 每天一次 | 照資料的 **UTC 日期**切天（VictoriaLogs 存的是 UTC），`now` ＝那天結束、時間窗用預設的 24 小時；候選業務鍵每天各挑一次，畫面列最後挑出的那天 |
| 上傳 | `PUT /api/files?name=&settings=`，本文就是檔案原文（不用解析 multipart）；一份最多 200 MB、全部最多 50 萬筆（成本上限） |
| 關係圖 | 原生 SVG：系統排一圈、主機放在系統外側；同一對只一條線（顏色、虛線、箭頭的規則跟儀表板一樣），滑鼠停在線上看細節 |
| `logsql.py` | 從 `tests/` 搬到 `tools/sandbox/`；`tests/conftest.py` 改從那裡 import，「假的跟真的一樣」的測試照舊把關 |

**驗證狀態**：
- 實測過：`tests/test_sandbox.py` 7 個測試；全套測試 SQLite 517 個全過（`test_server` 有既有的 WinError 10053 不穩，乾淨的 main 上同樣 3 次失敗 2 次，跟這次無關）。
  在瀏覽器上傳三種格式的**模擬**日誌（JSON lines、多行純文字、IIS W3C）：預覽、欄位涵蓋、改欄位改名後重新剖析、跑 3 天的快照（11 條關係：3 條 hosted_on、1 條 access_log、7 條 shared_key，含「候選 → 確立」）都正常，主控台沒有錯誤。
- 沒測過：**真的現場日誌**（格式、編碼、量）；50 萬筆在記憶體裡跑不跑得動；Big5／UTF-16 編碼的檔案（沿用 `log_inventory` 的判斷，沒在沙盒裡試）；PostgreSQL（沙盒只用暫存 SQLite）。

## 12. 頁籤二的實作（事故重播）

| 項目 | 實作 |
| --- | --- |
| 一輪的步驟 | 選的系統各做一筆告警（規則名稱「沙盒模擬告警」、P2、告警開始＝畫面上填的時間）→ `main.observe`（合併的連結，跟正式同一條規則）→ `grouping.converge` → `main.evidence_for`（證據）→ `main._analyze`（問 LLM、檢查回答、依據等級）。沒有 `outputs`、不寫註記：註記只用 `report.render` 排出來 |
| `src/` 的改動 | 只有一個：`main._analyze` 裡收證據那段抽成 `main.evidence_for`，`_analyze` 多一個 `evidence` 參數（已經收好就直接用）。沙盒先收證據給人看，再把同一包交給 `_analyze`，看到的就是分析用的那一包；正式那一輪的行為沒變 |
| 關係 | 用頁籤一最近一次快照的資料庫複本：存取日誌、service graph 學到的呼叫會進「系統上下游關係」那一包；重播記下的關係寫在複本，不寫回快照。沒跑過快照就只有這次自己看到的 |
| 時間 | 告警開始與分析的時間點（now）都是 UTC。勾系統時預設帶它第一筆訊息裡有 ERROR 字樣的時間、now ＝再過 15 分鐘（只是預設值，不是判斷）；證據的時間窗照正式的 `Window.of_incident` |
| 畫面 | 合併的連結、每張事故的註記第 2 行、因果鏈與依據等級（有問 LLM 時）、證據概況（`report.overview`）、每一包證據的原樣、送給 LLM 的完整內容與字數、註記預覽 |
| LLM | 預設不問：沙盒的設定沒有 `llm.url`，`analyze_full` 不連線、第 2 行是 `[未經分析]`。啟動時給了 `--llm config.yaml` 才讀那份設定，**只借 `llm` 一段**（網址、模型、金鑰、選項），Grafana 還是沙盒自己；畫面上勾了「問 LLM」、按確認才送。畫面只拿得到主機與模型，金鑰不出程式 |
| `log.level` | 做頁籤二時發現純文字日誌沒有等級欄位，錯誤日誌一筆都撈不到（正式的查詢比的是 `log.level`）。改成跟 `deploy/fluent-bit/` 的範例一樣：純文字行首的等級字樣（可以有中括號）拆成 `log.level`、從訊息拿掉（可以關）；JSON 的 `level` 預設改名成 `log.level`（mq-broker 範例）。IIS 沒有等級欄位，頁籤一會列成缺口 |

**驗證狀態**：
- 實測過：`tests/test_sandbox.py` 12 個（頁籤二 5 個：只問日誌、不送任何別的請求；跟正式一樣不因為只有存取日誌的呼叫就合併；沒說要問就不問 LLM、問的時候只用 llm 那一段的網址與金鑰；HTTP；行首等級）。
  全套測試 SQLite 521 過，1 個失敗是 `test_server` 既有的 WinError 10053 不穩。
  瀏覽器上傳三種格式的模擬日誌、跑快照、重播 lot-gw：撈到那筆多行的錯誤、關係帶出快照學到的存取日誌呼叫、證據概況、送給 LLM 的內容（1941 字）、註記預覽都正常，主控台沒有錯誤。
- 對真的 LLM 問過一次（2026-12-19，OpenRouter `openai/gpt-6-luna`，模擬日誌重播 lot-gw）：11 秒回來、通過檢查（`[LLM 推論]`）。
  因果鏈第一步是 lot-gw（直接證據，引用那筆多行錯誤的原文、事故前 0 次 → 期間 1 次）；recipe-svc 只因為存取日誌的關係被列成別的解釋（推測），
  模型自己寫明「不足以證明 recipe-svc 是故障源」。送出 1941 字。
- 沒測過：真的現場日誌；PostgreSQL；別的模型。
