# 日誌沙盒（本機上傳驗證工具）

`python -m tools.sandbox [--port 8765] [--llm config.yaml]`，開 `http://127.0.0.1:8765/`。開發與導入用，不進映像檔。

拿到現場的日誌檔，不用架 Grafana、VictoriaLogs、Elasticsearch，在本機網頁上傳就能看到：

1. **Ontology 快照**切出了什麼（系統、主機、業務鍵、`hosted_on`／`shared_key`／`access_log`、欄位缺口），分得出是**欄位沒切對**還是 **Ontology 沒學對**。
2. **事故的一輪**會拿到什麼證據、送給 LLM 的完整內容、註記長什麼樣，以及（選擇性）LLM 會怎麼說。

---

## 1. 三條界線

| 界線 | 做法 |
| --- | --- |
| **跟正式環境完全隔開** | 放 `tools/sandbox/`，自己啟動，只綁 `127.0.0.1`；Host 不是本機（DNS rebinding）、Origin 是別的網站一律 403。不讀 `config.yaml` 的 `database.url`，資料庫是暫存的 SQLite，程式結束就刪。不建 `outputs.Outputs`、不寫註記 |
| **不發任何網路請求**（除非問 LLM） | 給 `Grafana` 的 transport 是沙盒自己的處理器：只回 LogsQL 查詢，**其他路徑一律回 400**（註記、指標、Trace 都是）。程式多了一個出口，沙盒也是結構上送不出去，不是靠記得不呼叫 |
| **同一套邏輯，不重寫** | 用正式的 `src/logs.VictoriaLogs`、`src/snapshot.run`、`src/main`（`observe`、`evidence_for`、`_analyze`）。沙盒只負責「把檔案變成資料列」和「把結果畫出來」，`tools/sandbox/` 不寫判斷邏輯（CLAUDE.md 第 4 節） |

## 2. 怎麼組：假的 VictoriaLogs，不是第三套查詢

```
上傳的檔案 ──剖析──▶ 資料列（VictoriaLogs 的形狀：_time、_msg、欄位）
                         │
src.logs.VictoriaLogs ──▶ src.grafana.Grafana ──transport──▶ 沙盒處理器 ──▶ logsql.run(資料列, 查詢)
（正式的程式，一行不改）                                      （只接 /select/logsql/*，其餘 400）
```

`tools/sandbox/logsql.py` 是一個小型的 LogsQL 解譯器，**只懂 aiops-lite 會送的那幾種查詢**，跟測試的假 Grafana（`tests/conftest.py`）用同一份。
`tests/test_grafana.py` 的「假的跟真的答案一樣」逐條跟真的 VictoriaLogs 錄下來的回應比對，沙盒自動受到同一個測試保護：
程式改了查詢寫法、沒同步改解譯器，測試就會壞。改查詢要重跑 `record_victoria.py`，禁只改 `logsql.py` 迎合（CLAUDE.md 第 6 節）。

不做記憶體版的 `LogStore`：那等於 VictoriaLogs、Elasticsearch 之外的第三套查詢語意，每個方法都要重寫，跟正式的結果會慢慢對不上，又沒有東西把關。

## 3. 剖析上傳的檔案（`tools/sandbox/load.py`）

格式自動判斷：JSON lines、IIS W3C、純文字（多行合併成一筆）。每份檔案的剖析設定：

| 設定 | 說明 |
| --- | --- |
| 系統名稱 | 檔案裡沒有 `service.name` 時由人填；JSON 裡本來就有的照用 |
| 格式、時區 | 純文字與 W3C 的時間常常沒寫時區；每份檔案一個（預設 `+08:00`）。時區寫錯整份不讀、說原因 |
| 欄位改名 | 例如 IIS 的 `c-ip → client.address`、`s-ip → host.ip`；JSON 的 `level` 預設改名成 `log.level`。這是現場收集端該做的事，沙盒替它做，預設值跟 `deploy/fluent-bit/` 的範例一致 |
| 每筆都補上的欄位 | 例如 `host.name`、`host.ip`（不蓋掉檔案裡本來有的） |
| 行首等級 | 純文字行首的等級字樣（可以有中括號）拆成 `log.level`、從訊息拿掉（可以關），跟 `deploy/fluent-bit/app-text.yaml` 一樣；不拆的話正式的錯誤查詢（比 `log.level`）一筆都撈不到 |

純文字日誌只留 `_time`、`_msg` 與設定補上的欄位（跟現場收集端沒有拆欄位時一樣）；訊息裡的 `key=值` 由 Ontology 自己從 `_msg` 拆，畫面上寫成「訊息裡的 lot_id=…」，跟結構化欄位分開講。
時間剖析不出來、沒有系統名稱的那一筆不收，照實數給人看，不補、不猜。改了設定按「重新剖析」，上一次的快照結果自動收掉。

上限（成本上限，不影響判斷）：一份最多 200 MB（`MAX_UPLOAD_BYTES`）、全部最多 50 萬筆（`MAX_ROWS`，資料都在記憶體、每條查詢掃一遍）。上傳是 `PUT /api/files?name=&settings=`，本文就是檔案原文（不解析 multipart）。

## 4. 頁籤一｜Ontology 快照驗證

| 區塊 | 內容 |
| --- | --- |
| 欄位預覽 | 每份檔案：格式、編碼、時區、剖析幾筆收幾筆、時間範圍、統一欄位的涵蓋（`host.name 240/240`，缺的標紅）、前 5 筆剖析後的欄位（`_time`（UTC）、`service.name`、`log.level`、`host.name`、`host.ip`、`client.address`、`_msg`）、其他欄位名稱 |
| 欄位缺口 | 每個系統：筆數、有資料的日期、各欄位幾筆；缺 `host.name`（學不到主機）、缺 `host.ip`（別人的存取日誌對不回它）、缺 `client.address`（不是存取日誌就正常）照實列出 |
| 跑快照 | 照資料的 **UTC 日期**每天跑一次 `snapshot.run`（`now`＝那天結束、時間窗用預設的 24 小時），多天的日誌就會跑出「候選 → 確立」，跟正式排程一樣 |
| 每次排程 | 時間窗、每個系統抽幾筆、靜默、查失敗、寫了幾條邊、存取日誌的來源位址對照（matched／self／ambiguous／no_owner） |
| 關係圖 | 原生 SVG（不引入圖形函式庫）：節點是系統，**名字底下的灰字是主機**（快照最近一次看到的），主機不畫成點和線；紫線＝存取日誌（呼叫）、黃線＝共用業務鍵（方向不明）、虛線＝全部都還是候選；同一對只一條線，滑鼠停在線上看細節 |
| 關係清單 | 種類、兩端、說明（鍵的樣式、兩邊各是哪個欄位、包含比例）、狀況（確立 n/m、候選）；`hosted_on` 照樣列在表上 |
| 候選業務鍵 | 每個系統挑出的欄位、值的樣式、種類數、例子、哪一天挑出。**例子的值只顯示在沙盒**，正式的快照算完比例就丟、不落地 |

## 5. 頁籤二｜事故重播

| 項目 | 實作 |
| --- | --- |
| 一輪的步驟 | 選的系統各做一筆告警（規則名稱「沙盒模擬告警」、P2、告警開始＝畫面上填的時間）→ `main.observe`（合併的連結，跟正式同一條規則）→ `grouping.converge` → `main.evidence_for`（證據，含查證範圍、主機標籤、缺席比對）→ `main._analyze`（問 LLM、檢查回答、依據等級）。不寫註記：註記只用 `report.render` 排出來 |
| 關係 | 用頁籤一最近一次快照的資料庫複本：存取日誌、學到的 `shared_key` 與主機都會進證據；重播記下的關係寫在複本，不寫回快照。沒跑過快照就只有這次自己看到的 |
| 時間 | 告警開始與分析的時間點（now）都是 UTC。勾系統時預設帶它第一筆**訊息裡有 ERROR 字樣**的時間、now＝再過 15 分鐘（只是預設值，可以改）；證據的時間窗照正式的 `Window.of_incident` |
| 畫面 | 合併的連結、每張事故的證據概況（`report.overview`）、每一包證據的原樣（可展開）、送給 LLM 的完整內容與字數、註記預覽；有問 LLM 時另有因果鏈與依據等級 |
| LLM | 預設不問：沙盒的設定沒有 `llm.url`，`analyze_full` 不連線、第 2 行是 `[未經分析]`。啟動時給了 `--llm config.yaml` 才讀那份設定，**只借 `llm` 一段**（網址、模型、金鑰、選項），Grafana 還是沙盒自己；畫面上勾了、按確認才送，按之前顯示會送到哪個主機。金鑰不出程式 |
| 沒接的 | 不讀人工覆寫檔 `ontology-overrides.yaml`；沒有 Trace、指標，那幾包照實是空的，證據概況寫原因 |

「不寫判斷邏輯」的代價：`main._analyze` 收證據那段抽成 `main.evidence_for`，`_analyze` 多一個 `evidence` 參數（已經收好就直接用）。沙盒先收證據給人看，再把同一包交給 `_analyze`，看到的就是分析用的那一包；正式那一輪的行為不受影響。

## 6. 結果接近但不等於現場（畫面上也有寫）

1. **欄位是沙盒剖析的**，不是現場收集端收的。改名規則沒對齊，結果就會不一樣。
2. **只模擬 VictoriaLogs**。現場用 Elasticsearch 的話，訊息文字的比對方式（斷詞）會有些不同；`count_values` 在 ES 上的結果以 ES 為準。
3. **沒有 Trace、沒有指標**：service graph、呼叫鏈、指標走勢那幾包是空的，那幾種關係不會出現。
4. **不讀 `.evtx`**：Windows 事件記錄要先匯出成文字或 CSV。
5. **它不取代評估**：改提示詞、改證據照舊看 `eval/run.py`（CLAUDE.md 第 6 節）。

## 7. 技術選擇（不加新依賴）

| 項目 | 選擇 | 原因 |
| --- | --- | --- |
| 網頁伺服器 | 標準函式庫 `http.server` | `src/server.py` 已經這樣用 |
| 上傳 | 前端用 `fetch` 一份檔案一個請求、直接送原文 | 不用解析 multipart（Python 3.13 拿掉了 `cgi`） |
| 畫面 | 一個 HTML 檔＋原生 JavaScript | 不需要建置流程 |
| 資料庫 | 暫存 SQLite（`src/db.py` 本來就支援） | 快照與 `relations_for` 原樣可用 |

檔案：`tools/sandbox/__main__.py`（啟動）、`server.py`（路由）、`core.py`（上傳、快照、重播）、`load.py`（剖析與欄位改名）、`logsql.py`（LogsQL 解譯器）、`page.html`。

## 8. 測試（`tests/test_sandbox.py`）與驗證狀態

- 沙盒處理器對 LogsQL 以外的請求一律回 400（註記、指標、Trace 的路徑都送不出去）。
- 同一批資料列：沙盒跑出的快照＝直接用測試的假 Grafana 跑出的快照（證明沒有另一套邏輯）。
- 三種格式各一份小樣本：剖析後的資料列形狀、時區換算、欄位改名、行首等級。
- 關係圖只畫系統之間的線，主機是節點的標籤；表格照樣列 `hosted_on`。
- 重播：只問日誌、不送任何別的請求；只有存取日誌的呼叫不合併；沒說要問就不問 LLM，問的時候只用 `llm` 那一段的網址與金鑰。
- 網頁：經 HTTP 上傳、改設定重新剖析、跑快照；Host 不是本機、Origin 是別的網站一律 403。

實測過：瀏覽器上傳三種格式的**模擬**日誌（JSON lines、多行純文字、IIS W3C），預覽、欄位涵蓋、重新剖析、多天快照（含「候選 → 確立」）、重播與註記預覽都正常；對真的 LLM 問過一次重播（OpenRouter），通過檢查。
沒測過：**真的現場日誌**（格式、編碼、量）；50 萬筆在記憶體裡跑不跑得動；Big5／UTF-16 編碼；PostgreSQL（沙盒只用暫存 SQLite）。
