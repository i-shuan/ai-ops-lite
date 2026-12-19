# CLAUDE.md - aiops-lite 開發規範

## 1. 架構紅線
- **單一入口**：日誌（VictoriaLogs/ES）、Trace（VictoriaTraces/Tempo）、指標（VictoriaMetrics）與註記一律經 **Grafana Editor Token** 與 `DatasourceProxy` 存取，嚴禁直連資料源或產線 DB。
- **偵測權在 Grafana**：平台不判異常、不加門檻。僅略過含 `[Test]`/`[測試]` 之規則（須列進 `problems`）。
  唯一例外：**缺席證據的收錄門檻**（`logs.absence_alpha`、`absence_min_values`，2026-12-19 使用者決定）只決定要不要交給 LLM，不偵測異常、不觸發任何動作，等級最多間接；不准再加別的門檻。
- **單進四出**：進＝Grafana Webhook；出＝註記、事故 API、修復請求、知識庫（無網址只記 `deliveries` 佔位）。不重啟、不改外部設定、不起子行程。
- **修復只認標籤**：僅依 `aiops_remediation` 標籤觸發（預設關、僅限進行中事故與觸發中告警、每組只送一次）。**LLM 嚴禁觸發或選擇修復**。
- **設定與部署**：唯一環境變數 `AIOPS_CONFIG_FILE`；機密（`config.yaml` / `*.secret.yaml`）不進 Git。服務單副本；快照為獨立 CronJob，共用 PostgreSQL（SQLite 限本機）。資料缺口在收集端或 `config.yaml` 修，不寫業務特判。

## 2. LLM 結論與安全（異動須先問）
- **版面與等級**：第 2 行固定 `根因分析｜[LLM 推論]` 或 `[未經分析]`；因果鏈 ≤4 步、別的解釋 ≤2 個；排版全在 `src/report.py`，禁反拆註記文字。依據等級由程式判、不印於註記、不寫成 `%`、不准模型調高。
- **憑據與降級**：Explore 連結由 `grafana.explore_url` 組，LLM 禁產網址。找不到機台/批號或第 1 步/結論系統名就整份捨棄（其餘僅刪該項）。失敗時標 `[未經分析]` 並只列 ≤5 行原文證據，不印計數自白。
- **建議只准唯讀**：可寫查詢確認或轉交角色評估；**嚴禁任何變更動作/指令**（含「依 SOP 重啟」）。具體變更指令（`iisreset`、`kubectl delete/rollout`、`DROP TABLE`…）一律擋；中文變更詞只擋指示語氣（句首或「請／執行／直接／先／再／就／依 SOP／把／將」之後），提到過去事件或紀錄的唯讀確認放行（`rca.changes_system`）。命中或含未知識別碼時，只清該步建議、保留分析。

## 3. 關係與 Ontology 快照（異動須先問）
- **關係來源**：僅限 `observed_calls`（service graph、事故呼叫鏈、錯誤日誌指名、`access_log` 單一宿主）與 `ontology_edges`（`hosted_on`、`shared_key`）。**手寫只准寫在 `ontology-overrides.yaml`**（`pin`／`block`，每輪重讀、讀時疊合，2026-12-19 使用者決定）：只影響查證範圍（關係、陪查、缺席），**永不合併事故**；只靠 `pin` 拉進來的等級最多推測。`hosted_on` 只當節點的主機標籤，不當陪查來源、不開放覆寫。
- **合併與快照**：`grouping.failing_links` 僅用當輪失敗呼叫或錯誤指名，**`hosted_on`/`shared_key`/`access_log` 永不拿來合併**，單靠關係點名一律為推測。唯一例外（**同輪防風暴**，2026-12-19 使用者決定）：同一輪裡，系統全被另一張事故的陪查範圍涵蓋的事故，可以附掛（`attached_to`）、不另外分析；只決定要不要分析，不合併、不改 `failing_links`；接受「同時間窗內相鄰系統獨立故障被附掛」的代價。快照只存結構與比例、**業務鍵原始值絕不落地**；切錯改收集端，禁手改快照。不同天看 2 次才確立；缺席分三種（找到／有其他日誌但無此鍵＝缺席／完全無日誌＝缺口）。

## 4. 模組邊界
- **單向依賴**：`grouping/promql/times/ontology` → `report/db/grafana/outputs` → `logs/traces/graph` → `evidence` → `rca` → `config` → `main` → `server`。`snapshot` 同 `main` 層；`src/` 禁 import `tools/`；`tools/sandbox/` 不寫判斷邏輯。
- **DB 無關性**：`evidence/` 與 `rca.py` 禁出現特定 DB 名稱或查詢語法；新後端須補 `test_backends.py`。時間統一用 `times.py`，時間窗/PromQL 用 `promql.py`。

## 5. 開發與驗證紀律
- **五把尺**（改前/改後各量，中任一條即過度設計）：① 為 1 個特例改整個規則？ ② 要別人配合改程式？ ③ 新增魔術數字？ ④ 變複雜卻沒變好？ ⑤ 半夜值班看不出差別？（豁免：`outputs.rag`、`Channel/DatasourceProxy`、`LogStore/TraceStore`）
- **嚴禁五假象**：① 不改測試遷就程式 ② 不寫死答案或 `if is_test`（未驗清單標「未驗證泛化」） ③ 不跳過測試/評估 ④ 不吞錯、不留跨輪可變狀態 ⑤ 不謊報全綠。
- **必做六招**：① 先復現（先紅後綠） ② 缺環境直接說做不到 ③ 對照自查（測清單外真實句防誤殺/漏抓） ④ 回報異動（標出 `tests/` 與 `try/except`） ⑤ 要實際指令與輸出證據（真實元件優先） ⑥ 同問題修 3 次未解即撤回重做。

## 6. 驗證與發版
```bash
python -m pytest tests -q                                          # SQLite（PG 設 TEST_DATABASE_URL）
helm lint deploy/helm/aiops-lite                                   # 動到 chart
python -m eval.run --set tuning && python -m eval.run --set heldout # 動 Prompt/前處理（改前後各跑）
python -m src.snapshot                                             # 動 Ontology（對真 Grafana）
```

 * 假真一致：改查詢須重跑 record_victoria.py 並過 test_grafana.py，禁只改 sandbox/logsql.py 迎合。
 * 評估與發版：整體掉 >10% 或 5/5 案例錯 ≥2 次才擋；禁為 heldout 調程式。打 tag 後更新 RELEASE_NOTES.md、Chart.yaml 與 README 測試數。
