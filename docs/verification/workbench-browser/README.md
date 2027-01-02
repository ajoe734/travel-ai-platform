# 工作台瀏覽器模擬驗證

任務 `VOICE-E2E-TRAVEL-01-DEV-52`（Chromium）、`VOICE-E2E-TRAVEL-01-DEV-60`（加入 Firefox 與 WebKit）、
`VOICE-E2E-TRAVEL-01-DEV-61`（串接正式 API 與 PostgreSQL）、`VOICE-E2E-TRAVEL-01-DEV-62`（併入 Work 的查核與
租約衝突）、`VOICE-E2E-TRAVEL-01-DEV-63`（轉接的查核與再送）、`VOICE-E2E-TRAVEL-01-DEV-64`（轉接先提交再外呼）、
`VOICE-E2E-TRAVEL-01-DEV-65`（窄螢幕觸控）、`VOICE-E2E-TRAVEL-01-DEV-66`（重點原位置與誤登出）、
`VOICE-E2E-TRAVEL-01-DEV-71`（訂位與退款決定）與 `DEV-FIX-8083868370B789AA`（獨立旅程隔離與逐案收證），
原卡 `VOICE-E2E-TRAVEL-01`。

**證據層級是瀏覽器引擎模擬，屬於開發證據。** 瀏覽器在 GitHub 的 Linux 主機載入 repo 內正式的
`clients/full_v1/thread-workbench.html` 與四個 mjs 模組。兩套案例分開執行：

| 工作 | `/v1` 由誰處理 | 核對重點 |
| --- | --- | --- |
| `workbench-browser` | [合成伺服器](../../../tests/full_v1_browser/server.mjs) | 鍵盤、焦點、重排、錯誤畫面，63 筆 |
| `workbench-api-browser` | [測試主機](../../../tests/full_v1_browser/api_server.py)轉交正式 `Application`、`ThreadRuntime` 與 PostgreSQL 16 | 接手、回覆、轉接、交還、決定、營運、旅客、商家設定與文件及拒絕情境的實際寫入結果，桌面 147 筆（49×3）、窄螢幕觸控 57 筆（19×3），合計 **204 筆**（`origin/dev@ba9fe7bc` 歷史 102 筆、首輪候選 `2ef52489` 159 筆，分別標明於下節） |

這份結果不是實機、輔助科技、正式環境、真實渠道或 Google 設計審查，**不得登錄為 `real_channels`、
`design_and_devices`、V1-AT-047 或 V1-AT-060 的證據**。WebKit 是 Playwright 自行建置的 Linux 版本，
**不得稱為 Safari 或 iPhone 實測**。

## 正式 API 瀏覽器流程隔離與逐案收證（DEV-FIX-8083868370B789AA）

### 原卡與接回位置

- 共用問題「工作台正式 API 瀏覽器流程隔離與逐案收證」，分支 `antigravity/dev-fix-8083868370b789aa`（base `origin/dev@ba9fe7bc504f5e4327644df1f923c34baab423de`）。
- 原卡 `VOICE-E2E-TRAVEL-01` 保留原交付與外部驗收（`operational_acceptance_sha`、`real_channels`、`native_voice_media`、`ragflow_measurements`、`design_and_devices`、`release_matrix`、`canary_recovery` 皆不由本卡關閉）。
- 本卡僅修改 `tests/full_v1_browser/api.spec.mjs`、`.github/workflows/workbench-browser.yml` 與本文件；接回位置即此三檔，未更動任何產品碼、原卡或候選。

### 首因定位與修正前耗時對照

`git diff 370cf894..ba9fe7bc -- tests/full_v1_browser/ .github/workflows/workbench-browser.yml` 為空，三筆 hosted `dev` push 執行跑的是完全相同的測試與工作流：

| 執行（`attempt 1`） | SHA | `workbench-api-browser` artifact | 統計 | `firefox FLOW-01` | `chromium FLOW-01` | `webkit FLOW-01` | `chromium-touch TOUCH-FLOW` | `firefox-touch TOUCH-FLOW` | `webkit-touch TOUCH-FLOW` |
| --- | --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| [53183567899](https://github.com/ajoe734/travel-ai-platform/actions/runs/53183567899) | `7cbc4c32` | `18420426293` | 102 通過、0 失敗 | 92.99s（passed，含 teardown） | 76.13s | 80.82s | 69.93s（69931ms） | 77.32s（77323ms） | 69.37s（69371ms） |
| [53202474799](https://github.com/ajoe734/travel-ai-platform/actions/runs/53202474799) | `370cf894` | `18427577136` | 101 通過、1 失敗（`timedOut`） | **96.31s（timedOut：90.00s + 6.32s After Hooks）** | 78.01s | 81.74s | 71.53s（71531ms） | 77.05s | 70.73s（70725ms） |
| [53209966814](https://github.com/ajoe734/travel-ai-platform/actions/runs/53209966814) | `ba9fe7bc` | `18429942668` | 102 通過、0 失敗 | 81.26s（passed） | 66.41s | 66.25s | 64.77s（64770ms） | 66.69s | 59.64s（59642ms） |

**首因結論（`53202474799/1` job `164752578150` artifact `18427577136` 之 `trace.zip`／`test.trace`）**：支持**多組獨立 `open(...)` PostgreSQL 環境串接於單一測試案例導致累積逾時**，未見最終業務斷言失敗、亦非等待條件卡死或登入／資料庫初始化失敗。依 `test.trace` 精確時間線：

- `+89.867s`：`cleared(...)` 結束。
- `+89.867s → +90.003s`：等候舊版第 1751 行 `await host.facts()` 期間觸發 `90_000ms` timeout（先記 timeout）。
- `+90.003s`：開始 `After Hooks`。
- `+90.030s → +90.035s`：舊版第 1752–1759 行 `expect(facts.documents/withdrawals/ingestion/onboarding_revisions/frozen_kinds/bank_events)` 才於 teardown 並行期間依序通過。
- `+96.316s`：最後一份 `api_server.log` attach 完成（總耗時 `96.31s`）。

| `firefox FLOW-01` 分段（`trace.zip`） | 時間區間 | 耗時 | 環境／流程 |
| --- | --- | ---: | --- |
| 1 | `+0.00s → +5.93s` | 5.93s | 預設 `open()`：接手、回覆、轉接查核、交還 |
| 2 | `+5.93s → +8.81s` | 2.88s | 同 `host`/`user`：`reviewProposalDraft(user, false)`（保留於 `FLOW-01`） |
| 3 | `+8.81s → +14.46s` | 5.65s | `open({ kind: 'decisions' })`：退款與訂位決定 |
| 4 | `+14.46s → +22.18s` | 7.72s | `open({ kind: 'operations' })`：受管營運桌面鍵盤 |
| 5 | `+22.18s → +30.63s` | 8.45s | `open({ kind: 'operations' })`：受管營運窄屏 320px 鍵盤 |
| 6 | `+30.63s → +48.14s` | 17.51s | `open({ voice_case: 'same', same_case_content: true })`：同案文字／AI／語音／斷線接回／轉接未接／停舊 AI／撤權 |
| 7 | `+48.14s → +69.50s` | 21.36s | `open({ kind: 'journey' })`：旅客本人與店長核對同一張訂單 |
| 8 | `+69.50s → +82.54s` | 13.04s | `open({ kind: 'merchant' })`：商家設定、渠道連線、持續授權規則與導入 |
| 9 | `+82.54s → +90.035s` | 7.50s | `open({ kind: 'documents' })`：受管文件對帳、題庫補測與撤回遺失回應（`+89.867s` 結束 `cleared()` 後觸發 `90_000ms` 逾時，`+90.003s` 進入 After Hooks，舊版 1752–1759 行於 `+90.030s–+90.035s` 通過） |

修正前其他複合案例耗時（`origin/dev` 歷史基線，`53202474799/1`／`53209966814/1`）：

| 原複合案例 | `53202474799/1`（chr / ff / wk；觸控為 `-touch`） | `53209966814/1`（chr / ff / wk；觸控為 `-touch`） |
| --- | --- | --- |
| `STATE-01` | 37.02s / 44.64s / 31.36s | 35.06s / 39.32s / 27.22s |
| `CUT-REPLY` | 7.78s / 10.32s / 8.51s | 7.54s / 8.35s / 8.31s |
| `CUT-RETURN` | 15.09s / 16.77s / 15.03s | 10.85s / 12.77s / 11.10s |
| `HALF-TRANSFER` | 6.91s / 6.84s / 7.14s | 5.64s / 5.54s / 5.35s |
| `MOVED-TAKEOVER` | 13.04s / 14.79s / 11.20s | 9.64s / 12.95s / 8.08s |
| `REVOKE-WRITE` | 7.83s / 7.39s / 5.70s | 6.41s / 6.48s / 4.82s |
| `REVOKE-READ` | 8.09s / 7.87s / 5.62s | 7.62s / 5.89s / 4.92s |
| `SHAPE-01` | 11.06s / 12.73s / 9.15s | 8.94s / 9.71s / 7.97s |
| `TOUCH-LATE` | 22.59s / 26.02s / 22.34s | 18.79s / 21.09s / 18.77s |
| `TOUCH-AGAIN` | 9.67s / 10.54s / 10.02s | 7.96s / 7.97s / 7.86s |

### 獨立旅程清單與分母變更（102 → 159 → 204）

版本分母歷程（歷史數字均保留並標明適用版本）：

- `origin/dev@ba9fe7bc`（歷史基準）：桌面 27×3=81、觸控 7×3=21，合計 **102**。
- 首輪候選 `2ef52489`（Codex 退修）：桌面 40×3=120、觸控 13×3=39，合計 **159**。首輪仍留有 7 案在單一測試回呼內開啟多組獨立主機（`CUT-RETURN`、`HALF-TRANSFER`、`STATE-DECISION-LIFECYCLE`、`STATE-DECISION-MISMATCH`、`MOVED-TAKEOVER`、`TOUCH-LATE`、`TOUCH-AGAIN`）。
- 本輪候選（PR #673 第二輪）：桌面 **49×3=147**、觸控 **19×3=57**，合計 **204**。共 68 個頂層測試：65 案為單一 `open(...)` 主機、2 案為獨立 `phone-acceptance` 資料庫（`PHONE-ENTRY`、`TOUCH-PHONE`）、1 案 `TOUCH-LATE` 保留成對的「遠離登出 → 對準登出」共用 `target` 高度測量（其餘 5 組獨立落點情境已分拆為 `TOUCH-REPAINT-*`）。

未放寬任何逾時、未增加重試、未刪除任何斷言或操作。先前紀錄曾誤以「1055 行」概括 `api.spec.mjs` 的 `expect` 數量；改用可重跑正則核對 `2ef52489`、`390df4b2`、`7343ebc6` 與本版結果完全一致：`\bexpect\(` = **1032**、`\bexpect\.soft\(` = **13**、`\bexpect\.poll\(` = **19**、呼叫合計 `\bexpect(?:\.soft|\.poll)?\(` = **1064**（較 `origin/dev@ba9fe7bc` 的 **1063** 多 1，未刪除任何斷言）、含 `\bexpect\b` 行數 = **1065**（含第 11 行 `import`）、`\bexpect\b` token 總數 = **1071**。`merchantControls` 內七個共用 helper 維持 `merchantHelpers(touch)`，全部獨立生命週期皆具唯一、互不為子字串且可被 `--grep '<ID> '` 精確單一命中的識別碼。

| 新增案例識別碼 | 專案類型 | 原所屬案例 | 隔離環境／生命週期 | 引入輪次 | 保留內容 |
| --- | --- | --- | --- | --- | --- |
| `FLOW-DECISION` | 桌面（×3） | `FLOW-01` | `open({ kind: 'decisions' })` | 首輪 `2ef52489` | 退款與訂位決定、資料庫核對與 `finish_refund` |
| `FLOW-OPS-DESKTOP` | 桌面（×3） | `FLOW-01` | `open({ kind: 'operations' })` | 首輪 `2ef52489` | 受管營運報表、交辦、決定、觀察期、查核與支援票（桌面鍵盤） |
| `FLOW-OPS-NARROW` | 桌面（×3） | `FLOW-01` | `open({ kind: 'operations' })` | 首輪 `2ef52489` | 受管營運工作台窄屏 320px 鍵盤流程 |
| `FLOW-SAME-CASE` | 桌面（×3） | `FLOW-01` | `open({ voice_case: 'same', same_case_content: true })` | 首輪 `2ef52489` | 同案文字／AI／逐字稿錄音、斷線接回、轉接未接、停舊 AI、交還與撤權 |
| `FLOW-TRAVELER` | 桌面（×3） | `FLOW-01` | `open({ kind: 'journey' })` | 首輪 `2ef52489` | 旅客本人與店長核對同一張訂單 |
| `FLOW-MERCHANT-CONTROLS` | 桌面（×3） | `FLOW-01` | `open({ kind: 'merchant' })` | 首輪 `2ef52489` | 商家設定、渠道連線、持續授權規則與導入 |
| `FLOW-MERCHANT-DOCS` | 桌面（×3） | `merchantControls`（原巢狀於 `FLOW-01`） | `open({ kind: 'documents' })` | 首輪 `2ef52489` | 受管文件對帳、題庫補測與撤回遺失回應 |
| `CUT-DECISION` | 桌面（×3） | `CUT-REPLY` | `open({ kind: 'decisions' })` | 首輪 `2ef52489` | 決定提交後中斷、查核原操作與拒重送 |
| `CUT-RELOGIN-WORK` | 桌面（×3） | `CUT-RETURN` | 單一 `open()` | 本輪補齊 | 接手與交還各中斷一次，重登後用鍵盤從清單查回原工作（保留同庫連續流程與請求序列斷言） |
| `CUT-SWITCHED-WORK` | 桌面（×3） | `CUT-RETURN` | 單一 `open()` | 本輪補齊 | 交還失聯後同案換工作，從清單查核原工作不能冒認成功 |
| `HALF-RESULT-TRANSFER` | 桌面（×3） | `HALF-TRANSFER` | 單一 `open()`（`stage: 'RESULT'`） | 本輪補齊 | 轉接受理後結果未落帳，以原鍵查回結果且不再送出（`HALF-TRANSFER` 保留 `INTENT` 階段） |
| `STATE-DECISION-CHANGED` | 桌面（×3） | `STATE-DECISION-LIFECYCLE` | `open({ kind: 'decisions' })` | 本輪補齊（替代首輪複合案） | 決定開啟後變更或由他人拒絕時舊畫面送出遭拒與 `finish_refund` 409 |
| `STATE-DECISION-EXPIRED` | 桌面（×3） | `STATE-DECISION-LIFECYCLE` | `open({ kind: 'decisions' })` | 本輪補齊（替代首輪複合案） | 退款決定開啟後過期，送出遭拒且不寫入 |
| `STATE-DECISION-SWAPPED` | 桌面（×3） | `STATE-DECISION-LIFECYCLE` | `open({ kind: 'decisions' })` | 本輪補齊（替代首輪複合案） | 退款選項對調與新版同意不誤示原決定，同主機續完成訂位第二版核准 |
| `STATE-DECISION-MOVE` | 桌面（×3） | `STATE-DECISION-MISMATCH` | `open({ kind: 'decisions' })` | 本輪補齊（替代首輪複合案） | 訂位決策換工作時拒絕且不阻擋同清單退款 |
| `STATE-DECISION-STRIP` | 桌面（×3） | `STATE-DECISION-MISMATCH` | `open({ kind: 'decisions' })` | 本輪補齊（替代首輪複合案） | 訂位決策缺內容時拒絕且不阻擋同清單退款 |
| `STATE-DECISION-REQUOTE` | 桌面（×3） | `STATE-DECISION-MISMATCH` | `open({ kind: 'decisions' })` | 本輪補齊（替代首輪複合案） | 訂位報價換版時拒絕且不阻擋同清單退款 |
| `MOVED-RETRY-SAME` | 桌面（×3） | `MOVED-TAKEOVER` | 單一 `open()` | 本輪補齊 | 接手未送達且另一分頁交還後保留原工作，409 後先讀租約再查本人事件 |
| `MOVED-RETRY-SWITCHED` | 桌面（×3） | `MOVED-TAKEOVER` | 單一 `open()` | 本輪補齊 | 接手未送達且另一分頁交還後換工作，409 後先讀租約再查本人事件 |
| `REVOKE-DECISION-WRITE` | 桌面（×3） | `REVOKE-WRITE` | `open({ kind: 'decisions' })` | 首輪 `2ef52489` | 停在決定畫面撤權後寫入遭拒並清空畫面 |
| `REVOKE-DECISION-READ` | 桌面（×3） | `REVOKE-READ` | `open({ kind: 'decisions' })` | 首輪 `2ef52489` | 停在決定畫面撤權後讀取遭拒並清空畫面 |
| `SHAPE-DECISION` | 桌面（×3） | `SHAPE-01` | `open({ kind: 'decisions' })` + 合成伺服器 | 首輪 `2ef52489`（本輪修正標題） | 比對決定 API 合成與正式之 JSON 欄位及收據業務狀態 `accepted.status`（**未**比對兩端 HTTP 狀態碼與標頭） |
| `TOUCH-DECISION-FLOW` | 觸控（×3） | `TOUCH-FLOW` | `open({ kind: 'decisions' })` | 首輪 `2ef52489` | 觸控連點完成退款與訂位決定 |
| `TOUCH-OPS` | 觸控（×3） | `TOUCH-FLOW` | `open({ kind: 'operations' })` | 首輪 `2ef52489` | 320px 觸控受管營運全流程 |
| `TOUCH-DECISION-RENEW` | 觸控（×3） | `TOUCH-FLOW` | `open({ kind: 'decisions' })` | 首輪 `2ef52489` | 觸控完成訂位決策第二版核准（附圖 `TOUCH-DECISION-RENEW-booking-v2-320.png`） |
| `TOUCH-TRAVELER` | 觸控（×3） | `TOUCH-FLOW` | `open({ kind: 'journey' })` | 首輪 `2ef52489` | 觸控旅客本人與店長核對同一張訂單 |
| `TOUCH-MERCHANT-CONTROLS` | 觸控（×3） | `TOUCH-FLOW` | `open({ kind: 'merchant' })` | 首輪 `2ef52489` | 觸控商家設定、渠道連線、持續授權規則與導入 |
| `TOUCH-MERCHANT-DOCS` | 觸控（×3） | `merchantControls`（原巢狀於 `TOUCH-FLOW`） | `open({ kind: 'documents' })` | 首輪 `2ef52489` | 觸控商家受管文件對帳、題庫補測與撤回遺失回應 |
| `TOUCH-REPAINT-REPLY` | 觸控（×3） | `TOUCH-LATE` | 單一 `open()` | 本輪補齊 | 回覆重繪後同位置再點一下不送出第二筆寫入 |
| `TOUCH-REPAINT-TRANSFER` | 觸控（×3） | `TOUCH-LATE` | 單一 `open()` | 本輪補齊 | 轉接重繪後同位置再點一下不送出第二筆寫入 |
| `TOUCH-REPAINT-CUT` | 觸控（×3） | `TOUCH-LATE` | 單一 `open()` | 本輪補齊 | 轉接後中斷重繪後同位置再點一下不送出第二筆且不登出 |
| `TOUCH-REPAINT-LOST` | 觸控（×3） | `TOUCH-LATE` | 單一 `open()` | 本輪補齊 | 轉接未送達後查核重繪再點一下不送出第二筆 |
| `TOUCH-REPAINT-RESEND` | 觸控（×3） | `TOUCH-LATE` | 單一 `open()` | 本輪補齊 | 再次送出轉接重繪後同位置再點一下不送出第二筆 |
| `TOUCH-RELEASE-AGAIN` | 觸控（×3） | `TOUCH-AGAIN` | 單一 `open()` | 本輪補齊 | 交還成立後重點原位置，仍在原 Thread 且保留轉接收據（`TOUCH-AGAIN` 保留接手與後續回覆／查核） |

### 工作流閘門與配對負測更新

- `REQUIRED_CASES`（49）與 `REQUIRED_TOUCH_CASES`（19）逐案雙射對應 `tests/full_v1_browser/api.spec.mjs` 全部 68 個頂層 `test(`；`NEW_DESKTOP_CASES`（22）與 `NEW_TOUCH_CASES`（12）涵蓋相對於 `origin/dev@ba9fe7bc` 的全部 34 個新識別碼。
- `gate.mjs` 保留全部既有錯誤訊息字串，包含：
  1. 必要清單本身重複偵測（`${key} 重複列於必要清單（${count} 次）`）。
  2. 逐案耗時輸出（`- ${key}: ${status}（${(durationMs / 1000).toFixed(2)}s）`）。
- `Confirm missing or invalid API results fail`（首行啟用 `set -o pipefail`，`must_fail`／`must_fail_all` 改用 `return 1` 支援 `|| rc=$?` 捕捉）保留既有負測，並補齊：
  1. 桌面／觸控必要清單重複拒絕。
  2. 全部 22 個新增桌面識別碼與 12 個新增觸控識別碼於三種瀏覽器的漏案拒絕。
  3. 單一引擎重跑 `FLOW-DECISION`（Chromium）與 `TOUCH-DECISION-RENEW`（Chromium-touch）前先清除 `api-test-results`，確認可獨立執行且漏跑其他瀏覽器被拒。
  4. 全部 34 個新識別碼的重複、略過、失敗、不穩定拒絕檢查（合成 `synth` 僅用於驗收閘門規則）。
  5. **真實 Playwright runner 前段失敗隔離檢查**：透過 `WORKBENCH_TEST_FAIL_CASE=FLOW-01`（涵蓋全部 8 個桌面 `FLOW` 群組案，含 `FLOW-OPS-NARROW`、`FLOW-SAME-CASE`）與 `WORKBENCH_TEST_FAIL_CASE=TOUCH-FLOW`（涵蓋全部 7 個觸控 `FLOW` 群組案，含 `TOUCH-DECISION-RENEW`），實際呼叫 `npm run --silent test:api`（執行前先清除 `api-test-results`）。除要求正式 `gate.mjs` 非零外，由 `check_isolation` 核對 `report.errors` 為空、案例集合與總筆數完全雙射且每案恰 1 次、目標為單次 `unexpected/failed`，並依 Playwright 1.66.1 `JSONReporter` 契約**分欄精確核對**首錯 `results[0].error`（原始訊息須精確等於 `Error: 負測注入前段失敗：<ID>`，無 `value`/`cause`，若附 `stack` 其首行與堆疊行須合法）與完整陣列 `results[0].errors`（恰 1 筆，去除 ANSI 後首行精確等於同一錯誤訊息、僅容許 reporter 附加的來源片段與堆疊行且與原始 `error`/`location` 一致，拒絕子字串夾帶／錯 ID 後綴／額外錯誤行／`[cause]`／重複注入／缺首錯），其餘各案為單次 `expected/passed` 且不含 `error`/`errors`，`gate.mjs` 的 `錯誤：` 行恰為唯一預期一筆。同時以 `mutate_isolation` 對兩組實際報告驗證 `stack_only` 正例變體及配對重播 11 類異常（`drop_last`、`duplicate_all`、`append_skipped_last`、`report_errors`、`non_injected_fail`、`wrapped_marker_error`、`missing_first_error`、`extra_target_error`、`duplicate_injected_error`、`mismatch_first_error`、`passed_with_error`），並保存於 `api-test-results/standalone/isolation-{desktop,touch}-results.json`。
- 新增獨立步驟 `Run standalone FLOW-01 and TOUCH-FLOW evidence`（`if: ${{ !cancelled() }}`、`set -o pipefail`）：
  1. 分別執行 `FLOW-01`（三種桌面瀏覽器）與 `TOUCH-FLOW`（三種觸控瀏覽器）；每組執行前先清除 `api-test-results` 與對應輸出目錄避免讀到前次報告。
  2. 無論 `run` 成功或失敗（`|| run_rc=$?`），先保存當次 `results.json` 與可用 `artifacts/`（含失敗 trace）至 `$RUNNER_TEMP/standalone/{flow-01,touch-flow}/`；複製、JSON 結構解析（`node -e` 驗 `JSON.parse` 與 `suites` 陣列）、變異及負測錯誤皆限於當組（`copy_rc`、`parse_rc`、`neg_rc`），遇到空檔或截斷報告仍保留原始檔與 trace，確實執行第二組並保存結果後再以 `exit "$standalone_status"` 總結非零。
  3. 透過 `set -o pipefail` 確保 `gate.mjs | tee -a "$GITHUB_STEP_SUMMARY"` 漏掉、略過瀏覽器或遇到空檔／截斷報告時必回傳非零；內建空檔（0 位元組）與截斷檔（`{"suites":[`）負測，以及 `mutate_standalone` 針對 `webkit`／`webkit-touch` 配對重播漏項與略過反例（驗證 `bash -eo pipefail` 管線退出碼為 1）。
  4. 搭配 `api.spec.mjs` 的 `createStepTimer(testInfo)` 與 `stepTimers` `WeakMap`（鍵為 `testInfo`），為 `FLOW-01`（`db_init`、`sign_in`、`login_thread`、`claim`、`reply`、`transfer_check`、`release`、`proposal_draft`）與 `TOUCH-FLOW`（`db_init`、`sign_in`、`login_thread`、`claim`、`reply`、`transfer_check`、`release`）逐業務步驟記錄具名耗時、`steps_total_ms` 與 `first_failed_action`（涵蓋成功、拋錯、`expect.soft` 與逾時邊界）。`annotation.description` 以 getter 在 `timedOut`/`interrupted` 序列化或 `signIn`/`open`/`test.afterEach` 清理邊界首次凍結並轉為一般屬性，以 `Math.min(now, testStarted + testInfo.timeout)` 記錄未完成步驟的實際等待耗時（`in_flight_ms`），避免混入清理時間或被晚返回覆寫。
     - **計時架構版本區別**：`390df4b2` 使用 `hostInitMs`/`signInMs` `WeakMap` 僅在成功末尾輸出合計 `steps_ms`；`7343ebc6` 移除該 `WeakMap` 改用 `createStepTimer`，但只在步驟開始時計算 `in_flight_ms`（等待逾時時恆為 `0`）；本版保留 `createStepTimer` 並新增 `stepTimers` `WeakMap`、`test.afterEach`／fixture 邊界凍結與 getter，修正逾時耗時計算。
- 正式 `Run API browser cases` 顯式 `env -u WORKBENCH_TEST_FAIL_CASE npm run test:api`，保留純淨的 204 筆正式整組報告 `api-test-results/results.json`；`Require every API case` 將 `$RUNNER_TEMP/standalone` 整目錄複製回 `api-test-results/standalone/`，由 `Upload API evidence` 一併上傳且與正式整組報告完全分離。

### 交付品質與驗收證據表（依 `AI_COLLABORATION_GUIDE.md` §0.7）

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| 首輪退修 1／驗收 2、3：剩餘 7 組多主機測試仍共用單一結果 | `tests/full_v1_browser/api.spec.mjs`（`CUT-RETURN`、`HALF-TRANSFER`、`STATE-DECISION-LIFECYCLE`、`STATE-DECISION-MISMATCH`、`MOVED-TAKEOVER`、`TOUCH-LATE`、`TOUCH-AGAIN`）；`.github/workflows/workbench-browser.yml`（`REQUIRED_CASES`、`REQUIRED_TOUCH_CASES`、`NEW_*_CASES`） | `2ef52489` Node probe 顯示 53 案（40 桌面／13 觸控），上述 7 案各具多組獨立 `open()`／迴圈，首個 `open()` 拋錯即中止後續 → 本輪 68 案（49 桌面／19 觸控，204 筆）：65 案單 `open()`、2 案 `phone-acceptance`、`TOUCH-LATE` 保留成對 `target` 測量；雙射、子字串、精確 grep、`TOUCH-` 分區均通過，`expect` 正則核對一致（先前誤記 1055 行，實際呼叫數 1064） | Node 唯讀註冊與 `open()` 注入 probe 對照 `2ef52489` 與工作樹、`expect` 正則比對、`node --check tests/full_v1_browser/api.spec.mjs`（退出碼 0） | 實際三瀏覽器與 PostgreSQL 實跑 204/204 待獨審核准後 hosted `ci-full` 執行回填 |
| 首輪退修 2／驗收 2、4：隔離檢查改用真實 runner 並補單跑 `FLOW-01`／`TOUCH-FLOW` 分段收證 | `tests/full_v1_browser/api.spec.mjs`（`390df4b2` 使用 `hostInitMs`/`signInMs` `WeakMap`；`7343ebc6` 移除並改用 `createStepTimer`；本版保留 `createStepTimer` 並新增 `stepTimers` `WeakMap`）；`.github/workflows/workbench-browser.yml`（單跑與隔離步驟、`api-test-results/standalone/`） | `2ef52489` 僅以寫死 `passed` 的 `synth` 測閘門展示且漏列 `FLOW-OPS-NARROW`/`FLOW-SAME-CASE`/`TOUCH-DECISION-RENEW`，缺單跑 `FLOW-01`/`TOUCH-FLOW` → 改用真實 runner 單一前段失敗注入（8 桌面／7 觸控完整群組），並新增三瀏覽器單跑 `FLOW-01`/`TOUCH-FLOW` 分段計時與 JSON 保存；`WORKBENCH_TEST_FAIL_CASE` 僅命中目標案例 | Node probe 驗證 `FailFixtureCheck` 僅命中 `FLOW-01`／`TOUCH-FLOW`；抽取 `gate.mjs` 驗證 204 筆通過、714 項（34 新 ID × 3 引擎 × 7 類異常）全數拒絕、單跑及隔離閘門輸出；YAML 與 14 個 `run` 步驟 `bash -n`（退出碼 0） | 本 VM 禁止啟動 Playwright／PG，真實 runner 單跑與前段失敗隔離結果待核准後 hosted `ci-full` 實跑 |
| 首輪退修 3／驗收 1、4：`test.trace` 時序與 `SHAPE-DECISION` 標題／說明對齊 | `docs/verification/workbench-browser/README.md`（本節時間線、分母歷程、5 個額外複合案例耗時、`SHAPE-DECISION` 說明）；`tests/full_v1_browser/api.spec.mjs`（`SHAPE-DECISION` 標題） | `2ef52489` README 誤寫「`+90.04s` 通過全部斷言後逾時」，且 `SHAPE-DECISION` 宣稱比對 HTTP 狀態碼與標頭 → 本輪依 `53202474799/1` job `164752578150` artifact `18427577136` 之 `test.trace` 更正（`+89.867s` `cleared()` 結束後逾時、`+90.003s` After Hooks、`+90.030–90.035s` 舊版 1752–1759 行通過），並將 `SHAPE-DECISION` 對齊為 JSON 欄位與業務狀態 `accepted.status` | `gh api` 解析 artifact `18427577136`／`18429942668` 之 `results.json` 與 `trace.zip`（退出碼 0）；`python3 scripts/validate_repository.py`、`check_secret_hygiene.py`、`git diff --check`（退出碼 0） | 未驗項同上；歷史 DEV-52～DEV-71 章節原文保留 |
| 驗收 1（首輪紀錄保留）：定位 `53202474799/1` 首因 | `tests/full_v1_browser/api.spec.mjs`（`FLOW-01`、`TOUCH-FLOW`、`merchantControls`、`merchantDocuments`） | `53202474799/1`（`370cf894`）`firefox FLOW-01` 累積逾時 `96.31s`（`timedOut`）；對照 `53183567899/1`（`92.99s` 通過）與 `53209966814/1`（`81.26s` 通過），未見最終業務斷言失敗 | `gh run view 53202474799`／`53209966814`／`53183567899` 與 `trace.zip`；正式 `gate.mjs` 重播 `18427577136` 拒絕 `timedOut` 與 102（34×3）缺案（退出碼 1，如預期） | 修正後 hosted 三瀏覽器逐案耗時待 `ci-full` 回填 |
| 驗收 3、4（綜合回歸）：倉庫與 CI 契約驗證 | `.github/workflows/workbench-browser.yml`、`docs/verification/workbench-browser/README.md` | 保留既有 `paths`、`if: *full`、`concurrency`、鎖定安裝步驟與歷史章節 | `python3 -m pytest -q tests/ci/test_ci_fast_then_full_workflows.py tests/full_v1/acceptance/test_travel_voice_candidate_regressions.py`（14 passed，退出碼 0）；`pr-fast` 結果於 PR #673 查核 | 舊候選 `pr-fast` 參考：`2ef52489` run `53211741391`（checkout `963aadc4`）、`390df4b2` run `53214494688`（checkout `af9a8feb`）、`7343ebc6` run `53217118631` job `164798992544`（checkout `fc7787f4`）、`448f1c78` run `53219830420` job `164807578948`（checkout `5b1f9212`）；本輪新 SHA 須核對新 `pr-fast` 及核准後 `ci-full` |
| 第二輪退修 1／驗收 3、4：單跑閘門 `| tee` 缺少 `pipefail`，漏掉或略過瀏覽器仍退出 0 | `.github/workflows/workbench-browser.yml`（`Confirm missing or invalid API results fail`、`Run standalone FLOW-01 and TOUCH-FLOW evidence`） | 從 `53209966814/1` artifact `18429942668` 擷取 `FLOW-01`／`TOUCH-FLOW` 三筆並刪除／略過 `webkit` 或 `webkit-touch`：`390df4b2` 原管線於 `bash -e` 四例皆退出 0（已印錯誤） → 本輪獨立單跑步驟啟用 `set -o pipefail` 並內建 `mutate_standalone` 反例，於 `bash -e` 重播完整 3+3 退出 0、四例異常全數退出 1 且摘要保留確切錯誤訊息 | Python 抽取舊／新 YAML 管線與 `gate.mjs` 以 `bash -e` 實跑重播（退出碼符合預期）；14 段 `bash -n` 與 PyYAML 解析（退出碼 0） | 真實三瀏覽器單跑結果待獨審核准後 hosted `ci-full` 執行回填 |
| 第二輪退修 2／驗收 2、3、4：隔離負測僅以 `must_fail_all` 查訊息，未排除重複、追加略過或額外錯誤 | `.github/workflows/workbench-browser.yml`（`check_isolation`、`mutate_isolation`、`isolation-{desktop,touch}-results.json`） | 以 8 案桌面／7 案觸控合成報告重播：`390df4b2` 原 `must_fail_all` 對 `duplicate_all`、`append_skipped_last`、`report_errors` 兩組皆退出 0 → 本輪 `check_isolation` 通過正例（退出 0），並以退出碼 1 拒絕全部 7 類異常（`drop_last`、`duplicate_all`、`append_skipped_last`、`report_errors`、`non_injected_fail`、`target_passed`、`extra_unexpected`） | Python 抽取舊 `must_fail_all` 與新 `check_isolation`／`mutate_isolation`／`gate.mjs` 對照重播（退出碼符合預期）；整組 `gate.mjs` 重播 `18427577136` 拒絕、模擬 63/204 通過、34×3×7=714/714 異常拒絕 | 真實 Playwright runner 單一前段失敗注入報告待核准後 hosted `ci-full` 執行回填 |
| 第二輪退修 3A／驗收 1、4：`run` 失敗會在 `cp` 前退出、跳過次案且整組 `rm -rf` 會遺失單跑失敗 JSON 與 trace | `.github/workflows/workbench-browser.yml`（`Run standalone FLOW-01 and TOUCH-FLOW evidence`、`Require every API case`） | `390df4b2` 原兩段 `bash -e` 遇 `run` 回傳 1 即退出且未複製、跳過觸控並遭後續 `rm -rf` 清除 → 本輪重播 Case A（`FLOW-01` 失敗附 `trace.zip`、`TOUCH-FLOW` 通過）：兩組均執行、失敗 JSON 與 trace 保存於 `standalone/flow-01/`、`standalone/touch-flow/` 另存、整步退出 1，且與模擬整組 204 筆報告分離；Case B（預埋舊通過報告、`FLOW-01` 未產生新檔即失敗）：拒絕複製舊檔、摘要記錄未產生新報告、次案仍執行且整步退出 1 | Python 抽取新單跑與整組步驟以 `bash -e` 重播 Case A／Case B（退出碼與檔案隔離核對皆通過） | 本 VM 禁止啟動 PG／Playwright，實際 trace 檔案與 hosted `ci-full` artifact 待核准後回填 |
| 第二輪退修 3B／驗收 1、4：`FLOW-01`／`TOUCH-FLOW` 僅末尾記錄合計 `steps_ms`，無法讀出各業務步驟耗時與首個失敗動作 | `tests/full_v1_browser/api.spec.mjs`（`sanitizeTimingError`、`createStepTimer`、`FLOW-01`、`TOUCH-FLOW`） | `390df4b2` 僅末尾寫入 `steps_ms`（拋錯即遺失） → `7343ebc6` 改由 `createStepTimer(testInfo)` 即時更新單一 `timing` annotation（但逾時 `in_flight_ms` 恆為 `0`，已於下方第三輪退修 3 修正）；`expect` 可重跑正則核對：`expect(`=1032、`expect.soft(`=13、`expect.poll(`=19、`expect(?:\.soft|\.poll)?\(`=1064、含 `\bexpect\b` 行=1065、token=1071（與 `2ef52489`、`390df4b2`、`7343ebc6` 完全一致） | Node probe、`node --check tests/full_v1_browser/api.spec.mjs`、`python3 scripts/validate_repository.py`、`check_secret_hygiene.py`、`git diff --check`、兩檔 pytest 14 passed（全數退出 0） | 真實三瀏覽器各步耗時與 `first_failed_action` 數據待核准後 hosted `ci-full` 回填 |
| 第三輪退修 1／驗收 2、3、4：隔離負測攤平 `result.error` 與 `result.errors`，吞掉並存的 fixture 清理錯誤 | `.github/workflows/workbench-browser.yml`（`check_isolation`、`mutate_isolation`、桌面與觸控 7 項變異迴圈） | 以 YAML 原 `gate.mjs` 與隔離區段在 `bash -e` 下只替換 `npm` 邊界（8 桌面／7 觸控各一組）：正例（`error.message === errors[0].message === "Error: 負測注入前段失敗：<ID>"`、其餘 `expected/passed`）兩版皆退出 0；目標 `results[0].errors` 追加 `{message:"Error: fixture teardown failed"}`（`report.errors: []`）時 `7343ebc6` 完整區段與單呼皆退出 0（吞錯） → `448f1c78` 分欄核對拒額外錯誤（`extra_target_error` 由 0 改為 1），但其同字串比較誤拒正式 Playwright 序列化格式並保留 `includes` 寬鬆匹配（已於下方第四輪退修 1 修正） | Python 抽取 `7343ebc6` 與工作樹 YAML `gate.mjs` 及隔離區段以 `bash -e` 實跑（退出碼符合預期）；YAML 解析與 14 段 `bash -n`（退出碼 0） | 真實 Playwright runner 前段失敗注入報告待獨審核准後 hosted `ci-full` 實跑回填 |
| 第三輪退修 2／驗收 1、4：單跑首案失敗留下空／截斷報告時，無保護呼叫 `mutate_standalone` 導致提前退出並跳過次案 | `.github/workflows/workbench-browser.yml`（`Run standalone FLOW-01 and TOUCH-FLOW evidence`、`Require every API case`） | 以 `bash -e` 實跑原單跑步驟（只替換 `npm` 邊界）：`FLOW-01` 返回 1 附 `trace.zip` 與零位元組 `results.json` 或截斷檔 `{"suites":[` 時，`7343ebc6` 僅呼叫 `FLOW-01` 即提前退出 1 且無觸控報告 → 本版新增空檔與截斷檔 `SyntaxError` 負測、將 `cp`/`JSON.parse`/`suites` 陣列驗證/`mutate_standalone`/負測全限於當組（`copy_rc`、`parse_rc`、`neg_rc`）：空檔、截斷檔、合法失敗、預埋舊通過檔+無報告四例皆確實呼叫兩組、保留原始壞檔或拒複製舊檔並保存 `trace.zip` 與 `touch-flow/results.json`，摘要標示無法解析，總結退出 1 且與模擬整組 204 筆報告分離；正例兩組皆過且退出 0 | Python 抽取 `7343ebc6` 與工作樹單跑及 `Require every API case` 步驟以 `bash -e` 實跑（`REQUIRED_BROWSERS='chromium firefox webkit'`，退出碼與檔案隔離核對全數通過） | 本 VM 禁止啟動 PG／Playwright，實際壞檔／trace 與 hosted `ci-full` artifact 待核准後回填 |
| 第三輪退修 3／驗收 1、4：`createStepTimer` 只在開始時算 `in_flight_ms`，等待逾時時恆為 `0` | `tests/full_v1_browser/api.spec.mjs`（`stepTimers` `WeakMap`、`finalizeStepTimer`、`createStepTimer`、`open`/`signIn`/`test.afterEach` 邊界凍結）；`docs/verification/workbench-browser/README.md`（`TOUCH-FLOW` 修正前耗時、`WeakMap` 與 `expect` 口徑） | Node 唯讀 loader 收集兩案實際 `test` 回呼與 `afterEach`，可控 `performance.now`：`open` 987ms 後 `signIn` 懸置至 `t=90000`（`timedOut`+timeout error），`7343ebc6` 在 `t=90000` 與 `t=96000` 兩案皆輸出 `in_flight_ms=0`（`db_init` 懸置亦為 `0`） → 本版在 `timedOut`/`interrupted` 序列化 getter 與清理邊界首次凍結並以 `Math.min(now, testStarted + timeout)` 計算：兩案在 `afterEach` 與 getter 兩種路徑下皆穩定輸出 `db_init_ms=987, steps_total_ms=987, first_failed_action=sign_in, in_flight_ms=89013`（`db_init` 懸置為 `90000`），晚 reject／resolve 不覆寫首敗；正常成功（8 步／7 步 sum 一致、`first_failed_action=none`）、`db_init`/`sign_in` 拋錯、`expect.soft`（及 `soft` 後接同/後步拋錯）均保留首敗且不混入清理時間 | Node ESM loader probe 對照 `7343ebc6` 與工作樹（全數通過，退出碼 0）；`gh api` 讀取 artifact `18420426293` 補全 `TOUCH-FLOW` 基準耗時；`node --check tests/full_v1_browser/api.spec.mjs`（退出碼 0） | 真實 Playwright `workerProcessEntry.js` `Promise.race` 逾時序列化待核准後 hosted `ci-full` 實跑驗證 |
| 第四輪退修 1／驗收 2、3、4：`check_isolation` 以全文相等誤拒 Playwright 1.66.1 合法 `JSONReporter` 呈現，且 `includes` 誤收夾帶標記的非目標錯誤 | `.github/workflows/workbench-browser.yml`（`check_isolation`、`mutate_isolation`、桌面／觸控 `stack_only` 正例與 11 類變異迴圈）；參考鎖定 `playwright@1.66.1` `workerProcessEntry.js:45-63`、`lib/runner/index.js:1588-1613, 1907-1964, 4535-4563, 6121-6122` 與 `tests/full_v1_browser/api.spec.mjs:238-240` | 由 `package-lock.json` 取得並驗證兩份 1.66.1 tgz SHA-512（`playwright` `dc9JMi1m…`、`playwright-core` `lP5efAl+…`），以 Node `vm`（宿主 `Error` realm）收集兩案真實回呼與 `open` fixture，經鎖定 `serializeError`、`addLocationAndSnippetToError`、`JSONReporter._serializeTestResult` 序列化：有／無片段（含無色／ANSI 上色）與最短等價輸入共 5 類正例，`7343ebc6` 皆 `0/0`、`448f1c78` 兩組皆退出 `1`（報訊息不一致，完整 `bash -e` 在桌面即終止 `calls=1`）；兩欄同為 `Error: got Error: 負測注入前段失敗：<ID>-other` 時 `7343ebc6` 與 `448f1c78` 兩組皆誤收退出 `0` → 本版按 reporter 契約精確核對原始首錯與去 ANSI 後之格式化首行／片段／堆疊一致性：6 類正例（4 類真實序列化、`shortest_equiv`、`same_string`）兩組單呼皆 `0`、完整 `bash -e` 退出 `0` 且呼叫兩組（`calls=2`）；正式 `gate.mjs` 各自只報單一預期注入失敗並退出 `1`；17 類負例（`wrapped_marker_error`、`wrong_id_suffix`、`prefix_wrapped`、`formatted_extra_error_line`、`formatted_cause_line`、`raw_formatted_stack_mismatch`、`missing_first_error`、`extra_target_error`、`duplicate_injected_error`、`mismatch_first_error`、`non_injected_fail`、`passed_with_error`、`passed_with_errors_array`、`drop_last`、`duplicate_all`、`append_skipped_last`、`report_errors`）兩組單呼與完整 `bash -e` 全數退出 `1` | 臨時驗證腳本 `verify_isolation_r4.mjs`（exit 0，全數斷言通過）；`YAML + 14 段 bash -n`、`node --check tests/full_v1_browser/api.spec.mjs`、`git diff --check`、`python3 scripts/validate_repository.py`、`python3 scripts/check_secret_hygiene.py`、兩檔 pytest `14 passed`（全數退出碼 0） | 本 VM 禁止啟動瀏覽器或 PG，真實 204 筆、單跑與前段失敗隔離報告待獨審核准後 hosted `ci-full` 執行回填；本輪未改 `api.spec.mjs`、產品碼、逾時、重試或母卡 |

## 必要處理事項與訂位、退款決定（DEV-71）

- 商家在 320 px 寬的手機畫面可看到待決定的訂位與退款，閱讀原因、證據摘要、影響、金額與期限後選擇決定。
- 送出內容綁定畫面上的版本。過期、內容變更、他人已處理或撤權時，伺服器拒絕且不寫入，畫面顯示目前狀態。
- 連點四下、四個請求同時送出或回應中斷後查核，都只成立一筆決定。
- **畫面待設計審查。** 視覺稿尚未交付，沿用 Thread 畫面的樣式。

### 沿用的核准流程

| 決定 | 既有決策 | 送出後 |
| --- | --- | --- |
| 訂位 | `BOOKING_APPROVAL`，旅客同意報價後建立。讀取與核准沿用 `bookings/{work}/challenge`、`approve` | 建立一筆訂位任務，由 worker 送出並查核 |
| 退款 | `AFTERCARE_EXCEPTION`，試算超出自動退款上限時由售後服務建立。先前沒有入口可以決定 | 仍須旅客確認，再由售後服務重新核對並執行 |

- 核准、拒絕、確認 nonce、冪等與撤回都呼叫既有的 `approval_repository` 與 `PostgresAuthorizationRepository`，
  沒有新增資料表或核准規則。`services/application/decisions.py` 只負責讀取與投影。
- 新增的入口是 `GET /v1/decisions` 與 `POST /v1/refunds/{preview}/decide`，契約見
  [應用層說明](../../../specs/full_v1/application/README.md)。
- 訂位只有核准一個選項，與既有決策相同。不核准就不送出，到期失效。

### 修正前後

新案例併入既有編號，必要清單與工作流程沒有修改。

| 項目 | 基準（只加測試） | 產品碼 |
| --- | --- | --- |
| 完整 SHA | `a7df2dbb3614d271cbcfa4fac07d4aea5d69c2fe` | `903359b8accbae0f91c1341b4161efbf4238323b` |
| 瀏覽器執行 | [51970069307](https://github.com/ajoe734/travel-ai-platform/actions/runs/51970069307)，失敗 | [51978454341](https://github.com/ajoe734/travel-ai-platform/actions/runs/51978454341)，成功 |
| 合成 API 63 筆 | 通過 27、失敗 36、略過 0 | 通過 63、失敗 0、略過 0 |
| 正式 API 桌面 78 筆 | 通過 60、失敗 18、略過 0 | 通過 78、失敗 0、略過 0 |
| 正式 API 觸控 18 筆 | 通過 15、失敗 3、略過 0 | 通過 18、失敗 0、略過 0 |
| Repository validation | [51970069397](https://github.com/ajoe734/travel-ai-platform/actions/runs/51970069397)，失敗。資料庫測試 1511 通過、19 失敗，失敗都在 `test_decisions_http.py` | [51978454322](https://github.com/ajoe734/travel-ai-platform/actions/runs/51978454322)，成功。資料庫測試 1530 通過，其他 pytest 7534 通過，都是 0 失敗 |
| 決定的 Node 測試 7 筆，本機 | 通過 0、失敗 7 | 通過 7、失敗 0 |

- 上表的執行都早於本分支合併 `origin/dev`。交審的候選在 `903359b8` 之後加入本節、把 `origin/dev` 的 `42bd8fa5` 合併進本分支，並調整首頁順序，見下段。
  候選的執行編號與筆數列在 PR。
- 基準的產品碼與起點 `2926671d` 相同。基準的瀏覽器失敗案例在三種瀏覽器一致：合成的 KB-01、RWD、ZOOM、AUDIO-03、
  NEG-01、03、04、05，以及正式 API 的 FLOW-01、CUT-REPLY、STATE-01、REVOKE-WRITE、REVOKE-READ、SHAPE-01、TOUCH-FLOW。
- 基準的 `validate` 停在套件盤點，因為新測試引用了當時還不存在的模組，沒有執行到後面的測試，不列為行為重現。

本分支合併 `origin/dev` 後的調整（候選尚未進入 dev）：DEV-70 的 `PHONE-ENTRY` 與手機實測包 B05、B06 規定，首頁標題後按一次 Tab 到「Thread ID」，再按一次到
「開啟 Thread」。「必要處理事項」原本排在最前面，合併後會多出一次 Tab。現在移到「開啟 Thread」之後，實測包的步驟不變。
新增一筆 Node 案例核對順序，本機在合併後、調整前的 `5b203ac0` 失敗，調整後通過，這套共 8 筆。

先前的產品碼有四項失敗，都已處理。前三項出自 `10d2d337bceb3d05b513a7d597364149750e1c79`，第四項出自
`f080cd7ee80216c3772876f3cd84173759e35d3d`：

| 失敗 | 原因 | 處理 |
| --- | --- | --- |
| `test_revoked_or_unauthorized_actor_cannot_decide[refund]` | **產品缺陷。** 重算退款內容時沿用店長的執行權限，一般成員看到的是「內容已變更」。送出仍為 403 | 重算只比對內容，能否決定另由店長權限判斷。過期與變更情境也補上一般成員的核對 |
| 固定版反例 `test_workbench_counterexamples[fixed]` | 7 個新的 Node 案例放在會於固定版重跑的測試檔，改變了固定版的失敗數。固定版沒有這個功能，不算反例 | 改放獨立的 `workbench_decisions.test.mjs`，原檔還原 |
| KB-01，Chromium 與 WebKit（61／63） | 測試假設往回 Tab 會到第一個選項。群組還沒選擇時，這兩種瀏覽器到不了第一項 | 只改測試，進入群組後以方向鍵移動。[執行紀錄](https://github.com/ajoe734/travel-ai-platform/actions/runs/51970089632) |
| KB-01，WebKit（62／63） | **產品缺陷。** 以方向鍵移動選項後，焦點樣式的變動像素為 0，看不到停在哪一項 | 單選鈕在 `:focus` 時一律畫出外框。[執行紀錄](https://github.com/ajoe734/travel-ai-platform/actions/runs/51976071561) |

### 退修：候選 `8442205b`（Codex）

基準 `3a27862edc9a3ed80823a8aef28fca1c4a44d7b3` 只在被退的候選上加測試，產品碼相同。修正版是
`a9e377a5c1c4b780f99ebe478bce697ae1dba696`。兩者都由 PR 執行，資料庫是 hosted 的 PostgreSQL 16。
下表的測試除另註明外都在 `tests/db/full_v1_application/test_decisions_http.py`，經正式 HTTP 入口送出。

| 退修項目 | 修改 | 基準 | 修正版 |
| --- | --- | --- | --- |
| 1. 決策已不屬於原試算仍受理 | `refunds.bound()` 核對類型、工作、目標版本、雜湊、內容、送審角色、選項與期限。開啟、兩種決定、旅客確認與 worker 送出前都使用 | `test_refund_decision_must_still_belong_to_the_preview` 七種不符各兩個選項，14 筆失敗。工作、目標版本、角色、期限與選項不符時，同意回 `WAITING_CONSENT`，維持原條件回 `KEPT_ORIGINAL`。內容不符時同意已被 repository 拒絕，但畫面仍可決定，維持原條件會成立。類型不符時伺服器出錯 | 14 筆通過。畫面為 `CHANGED`、沒有確認、送出 409、沒有寫入 |
| 1 的後續。已有不符的同意時，旅客仍可確認 | `refunds.approved()` 只認目前版本的批准，並核對同一組條件 | `test_traveler_cannot_continue_from_an_unrelated_approval` 3 筆失敗，旅客收到 `ACCEPTED` | 3 筆通過，旅客為 409，沒有退款。測試另確認售後服務對同一筆也拒絕 |
| 2. 等鎖跨過期限仍受理 | `decisions.view()` 先核對內容再取時間。`refunds.merchant()`（現行由 `services/application/refunds.py:Refunds.__call__` 經 `_Review.merchant()` 承接）兩個選項寫入後都再核對期限，逾期整筆回滾 | `test_refund_deadline_reached_while_waiting_for_a_lock_is_refused` 5 筆中 4 筆失敗。等預算鎖時維持原條件成立，開啟畫面仍給確認。等決策列的鎖時兩個選項都成立 | 5 筆通過，都是 409、沒有寫入，重讀為 `EXPIRED` |
| 3. 沒有顯示需裁量額 | `decisions.content()` 回傳 `discretionary` 並寫進原因，畫面另列「需裁量額」。退款回應缺少這一欄時不提供決定 | `test_pending_list_and_card_show_reason_evidence_impact_amount_and_deadline[refund]`、`test_refund_reason_comes_from_the_reviewed_policy_result` 4 筆與 Node 1 筆失敗 | 全部通過。總額 3600、需裁量 2600 分開顯示，也涵蓋超出預算、兩個限制都超出與政策矛盾 |

- 對照組在兩版都通過：內容完全相同的第二版決策可以照常決定（2 筆），等預算鎖後同意在舊版已會拒絕（1 筆）。
- 等鎖的案例由另一交易持有鎖，確認請求在期限前已開始等候，期限過後才放開。期限由管理連線改為 5 秒後。
- 核准流程沒有第二套。`bound()` 的類型、工作、目標版本、雜湊與內容條件和 `Aftercare._proofs` 相同，但目前是兩處各寫一份，
  因為 `services/aftercare/` 不在本卡的修改範圍。抽成同一個函式須由 Supervisor 擴大範圍。
- 訂位的等鎖情境當時沒有案例。第三次退修已證實有同樣的缺口並修正，見該節。

| 執行 | 基準 `3a27862e` | 修正版 `a9e377a5` |
| --- | --- | --- |
| Repository validation | [51991470850](https://github.com/ajoe734/travel-ai-platform/actions/runs/51991470850)，失敗 | [51994679886](https://github.com/ajoe734/travel-ai-platform/actions/runs/51994679886)，成功 |
| 資料庫測試 | 通過 1538、失敗 22 | 通過 1560、失敗 0 |
| 其他 pytest | 通過 7653、失敗 5 | 通過 7658、失敗 0 |
| 瀏覽器 | [51991470778](https://github.com/ajoe734/travel-ai-platform/actions/runs/51991470778)，失敗 | [51994679885](https://github.com/ajoe734/travel-ai-platform/actions/runs/51994679885)，失敗，見下 |
| 合成 API 63 筆 | 通過 39、失敗 24、略過 0 | 通過 63、失敗 0、略過 0 |
| 正式 API 102 筆 | 通過 89、失敗 13、略過 0 | 通過 101、失敗 1、略過 0 |

瀏覽器基準的失敗中，合成 24 筆與正式 12 筆是新增的需裁量額核對，三種瀏覽器一致。另外兩筆與本卡的修改無關，兩版各一筆：

| 失敗 | 錯誤 |
| --- | --- |
| 基準，Firefox `PHONE-ENTRY` | 收尾的停止命令找不到狀態檔 |
| 修正版，WebKit 觸控 `TOUCH-PHONE` | 停止命令回報 `IncompleteRead` |

兩筆都停在 DEV-70 的 `phone-acceptance stop`。伺服器可能在關閉請求的回應送完之前就結束，而 `scripts/run_full_v1.py` 的
`_stop_phone_acceptance` 只處理 `OSError`，沒有處理 `IncompleteRead`。`TOUCH-PHONE` 的錯誤直接符合這個原因。
`PHONE-ENTRY` 的原始錯誤被收尾步驟蓋掉，同一原因是推測。該檔不在本卡範圍，沒有修改，這兩筆仍可能偶發失敗。
交審候選的執行編號與筆數列在 PR。

### 第二次退修：候選 `c4aa8a79`（Codex）

退款選項的說明可以和實際決定相反。`refunds.bound()` 只核對選項識別，第二版決策把兩個說明對調時仍視為原決策。
店長選「維持原條件」，送出的是 `APPROVE_EXCEPTION`，會記成同意例外。

`refunds.bound()` 改為核對識別、說明與順序，須和 `Aftercare.preview` 建立決策時相同。開啟、兩種決定、旅客確認與
worker 送出前都使用這個函式。

基準 `248272c9d2da5e6be5094da679b7fbee6e3e36c1` 只在被退的候選上加測試，產品碼相同。修正版是
`33e50e205459618d37b3094930e4c25c5e5909df`，產品碼修正在 `8a5ce0bc9a29f09e304c5f33d9c167c2b04138a2`。

| 只對調說明的情境 | 基準 | 修正版 |
| --- | --- | --- |
| 開啟並送出，`test_refund_decision_must_still_belong_to_the_preview[swapped-*]`，兩個選項各一筆 | 2 筆失敗。同意回 `WAITING_CONSENT`，維持原條件回 `KEPT_ORIGINAL` | 2 筆通過。畫面為 `CHANGED`、沒有確認、送出 409、沒有寫入 |
| 已有這一版的同意，旅客再確認，`test_traveler_cannot_continue_from_an_unrelated_approval[swapped]` | 失敗，旅客收到 `ACCEPTED` | 通過，旅客為 409，沒有退款 |
| 說明對調、重複或缺少，`test_refund_option_text_must_match_what_the_option_does` | 3 筆失敗，都視為原決策。正確配對的一筆通過 | 4 筆通過 |
| 畫面，STATE-01 | 三種瀏覽器都失敗，換版後仍顯示「等待決定」 | 三種瀏覽器都通過，顯示「內容已變更」且沒有選項，重新開啟也相同 |

- 對照組在兩版都通過：內容完全相同的第二版決策，兩個選項都能決定。
- 畫面程式沒有修改，它一直送出說明旁的那個選項。新增的 Node 案例核對說明、送出值與結果文字一致，選項換過順序也成立，兩版都通過。
  瀏覽器案例也改為依說明選擇，不再依位置。
- 說明文字目前在 `Aftercare.preview` 與 `refunds.OPTIONS` 各寫一份，原因同上節，`services/aftercare/` 不在本卡範圍。
  只改其中一邊時，正常的退款決定會變成 `CHANGED` 而不受理，對照組會失敗。
- `Aftercare._proofs` 只核對選項識別，不核對說明。這個情境由受理、旅客確認與 worker 送出前的核對擋下。

| 執行 | 基準 `248272c9` | 修正版 `33e50e20` |
| --- | --- | --- |
| Repository validation | [52003987569](https://github.com/ajoe734/travel-ai-platform/actions/runs/52003987569)，失敗 | [52006803548](https://github.com/ajoe734/travel-ai-platform/actions/runs/52006803548)，成功 |
| 資料庫測試 | 通過 1562、失敗 3 | 通過 1565、失敗 0 |
| 其他 pytest | 通過 7688、失敗 4 | 通過 7692、失敗 0 |
| 瀏覽器 | [52003987638](https://github.com/ajoe734/travel-ai-platform/actions/runs/52003987638)，失敗 | [52006803530](https://github.com/ajoe734/travel-ai-platform/actions/runs/52006803530)，成功 |
| 合成 API 63 筆 | 通過 63、失敗 0、略過 0 | 通過 63、失敗 0、略過 0 |
| 正式 API 102 筆 | 通過 98、失敗 4、略過 0 | 通過 102、失敗 0、略過 0 |

基準的失敗有兩筆不是這項缺陷：

- 其他 pytest 的第 4 筆是 Node 案例數登記仍為 9，實際 10 筆都通過。`33e50e20` 已更新登記。
- 正式 API 的第 4 筆是 Firefox 觸控 `TOUCH-PHONE`，停止命令回報 `IncompleteRead`，與上節記錄的偶發失敗相同，不在本卡範圍。

交審的候選只在 `33e50e20` 之後加入本節，執行編號列在 PR。

### 第三次退修：候選 `9252e4c3`（Codex）

訂位決策換成第二版後無法完成。開啟時讀的是最新版，核准卻固定用第一版，畫面一直提供送不出去的決定。
開啟時也沒有核對新版是否仍屬於旅客同意的報價，只移除固定版本會誤批。

- 開啟與送出共用 `BookingAuthority.review()`。`bound()` 核對類型、工作、目標版本、雜湊、內容、送審角色、選項識別與說明、期限，
  `consented()` 核對旅客同意的報價版本與同意紀錄。不符時畫面為 `CHANGED`、不給確認、送出 409。
- 核准使用同一交易與鎖內核對過的商家決策版本，再交給原有的 `approve_decision`。旅客報價的版本分開傳遞。
- 寫入後再核對一次期限，逾期整筆回滾。只有可以決定的店長才拿得到確認。

基準 `e50b58e3b01c18773341c5f3048a4fe0da63b443` 只加測試，產品碼與被退的候選相同。修正版是
`2169531a08944678b5c24443a3d706db200f10ad`，產品碼修正在 `980cd9ac3ac0bc0d3c66342c39074965a855f1ee`。
測試都在 `test_decisions_http.py`，經正式 HTTP 入口送出。

| 情境 | 基準 | 修正版 |
| --- | --- | --- |
| 內容相同的第二版，`test_same_content_second_version_is_decided_once[booking]` | 失敗。舊卡已拒絕，重開後四個送出都是 409 `AUTHORIZATION_STALE` | 通過。舊卡 409，重開後四個送出只成立一筆，批准記在第二版 |
| 第二版有一處不符，`test_booking_decision_must_still_belong_to_the_confirmed_quote` 8 筆 | 8 筆失敗。7 筆仍顯示可決定並給確認，類型不符時伺服器出錯 | 7 筆通過。類型不符的 1 筆因測試錯誤失敗，見下方說明 |
| 旅客同意不符，`test_booking_needs_the_original_traveler_consent` 3 筆 | 3 筆失敗。報價換版時核准成立。同意紀錄不符時送出為 403，沒有顯示 `CHANGED` | 3 筆通過 |
| 等鎖跨過期限，`test_booking_deadline_reached_while_waiting_for_a_lock_is_refused` 3 筆 | 3 筆失敗。等案件鎖或決策列的鎖後核准都成立，開啟畫面仍給確認 | 3 筆通過 |
| 過期、需求變更或沒有店長權限時仍給確認，`test_expired_or_changed_content_is_refused_and_shown[booking-*]`、`test_revoked_or_unauthorized_actor_cannot_decide[booking]` | 3 筆失敗，送出仍會拒絕 | 3 筆通過 |
| 畫面，STATE-01 與 TOUCH-FLOW | 三種瀏覽器都失敗，第二版送出後仍顯示「等待決定」 | 三種瀏覽器都通過，第二版核准一次並建立一筆訂位任務 |

第一次退修節原本寫訂位沒有等鎖缺口，並不正確。上表的等鎖案例在基準可以核准成立，已更正該節並一併修正。

基準另有 1 筆 `test_same_content_second_version_is_decided_once[refund]` 失敗，不是產品缺陷。測試輔助 `facts()` 沒有比對決策版本，
兩版決策的一筆核准被算成兩筆，`2169531a` 已修正。

| 執行 | 基準 `e50b58e3` | 修正版 `2169531a` |
| --- | --- | --- |
| Repository validation | [52021472489](https://github.com/ajoe734/travel-ai-platform/actions/runs/52021472489)，失敗 | [52040070504](https://github.com/ajoe734/travel-ai-platform/actions/runs/52040070504)，失敗，7 筆的原因見下方 |
| 資料庫測試 | 通過 1563、失敗 19 | 通過 1575、失敗 7 |
| 其他 pytest | 通過 7702、失敗 0 | 通過 7746、失敗 0 |
| 瀏覽器 | [52021472498](https://github.com/ajoe734/travel-ai-platform/actions/runs/52021472498)，失敗 | [52040070488](https://github.com/ajoe734/travel-ai-platform/actions/runs/52040070488)，成功 |
| 合成 API 63 筆 | 通過 63、失敗 0、略過 0 | 通過 63、失敗 0、略過 0 |
| 正式 API 102 筆 | 通過 96、失敗 6、略過 0 | 通過 102、失敗 0、略過 0 |

兩次執行測的都是 PR 合併結果。修正版的實際檢出 SHA 是 `948fcff558607aa3f360544d28d0162a94e5b4e9`。

修正版資料庫測試的 7 筆失敗：

- `test_booking_decision_must_still_belong_to_the_confirmed_quote[type]` 1 筆是測試錯誤。`CHANGED`、不給確認、409 與沒有寫入都已核對成立，
  失敗的是最後確認第二版仍待決定的檢查。`facts()` 只列訂位與退款決策，讀不到改了類型的第二版。
  現在依識別直接查兩個版本。
- `tests/db/full_v1_booking/test_demand_revision.py` 的 `test_unusable_recorded_revision_requires_new_quote` 6 筆，approve 與 dispatch
  階段各 3 筆，都是 `KeyError: 'nonce'`。這個案例先略過新檢查，重建舊版留下的決策。商家開啟決定時現在也核對需求版本，
  案例沒有略過這一處，所以取不到舊的確認。Supervisor 已將該檔加入本卡範圍。

兩處都只改測試，本卡的產品碼與 `2169531a` 相同，另合併了 dev 的其他變更。第二處調整後的案例如下：

| 階段 | 略過新檢查期間 | 恢復正式核對後 |
| --- | --- | --- |
| confirm | 只建立報價 | 旅客送出 409，沒有寫入 |
| approve | 旅客確認，商家取得舊的確認 | 重開為 `CHANGED`、不給確認。舊確認送出 409，沒有寫入，工作仍待決定 |
| dispatch | 旅客確認，商家核准 | 派送被拒，任務與工作取消，只多一筆撤銷，供應商沒有寫入 |

這 7 筆在交審候選的結果列在 [PR #544](https://github.com/ajoe734/travel-ai-platform/pull/544)，寫入本節時尚未執行。

### 第四次退修：候選 `2c7beff2`（Codex）

基準 `ccceef7fe508791c21a71cb834d1231e0d7d01ca` 只加測試，產品碼與被退的候選 `2c7beff277159afa4ce1e6edf3dc4326f8f12b3f` 相同。
修正版是 `24f9982a9423a86088b5fe2973adad36d9a82b35`。資料庫案例都在 `test_decisions_http.py`，經正式 HTTP 入口送出。
第二版決策由 `decision_shop.py` 的 `redecide` 建立，內容有變時一併重算 `payload_hash`。

三項的共同原因是畫面取自決策目前的版本。決策失配時，內容、工作與狀態都跟著錯。修正如下：

- 清單與畫面改取自來源：訂位是旅客同意的報價，退款是試算。識別、工作、工作狀態、金額與原因都不再取自失配的版本。
- 失配時的原因改為已變更，不說旅客已同意或仍可裁量。清單與畫面用同一句。
- 店內角色和內容分開核對。重算退款內容不看角色。沒有任何有效角色為 403，只有店長拿得到確認。執行退款仍只認店長。

| 退修項目 | 測試 | 基準 | 修正版 |
| --- | --- | --- | --- |
| 1. 一筆改版訂位使整個清單無法開啟 | `test_one_mismatched_version_leaves_the_rest_of_the_list_usable`，訂位與退款各三種：缺少原因所依據的項目、只剩無關內容、沒有內容 | 6 筆失敗。訂位三種分別為 `IndexError`、`KeyError`、`TypeError`。退款缺少裁量內容時為 `TypeError`，另兩種從清單消失 | 6 筆通過。清單 200、兩筆都在，失配的顯示已變更、沒有確認，新舊確認都 409、沒有寫入。另一筆照常完成 |
| 2. 換工作後看不到已變更 | `test_booking_decision_must_still_belong_to_the_confirmed_quote[work]`、`test_refund_decision_must_still_belong_to_the_preview[work-*]` | 3 筆失敗，`work_id` 是另一個工作 | 3 筆通過。工作、狀態與金額都是原來那一筆，`CHANGED`、沒有確認、409 |
| 2 的畫面。舊畫面送出後重讀、從清單重開 | STATE-01，訂位換到其他工作與缺少同意紀錄各一輪 | 三種瀏覽器都失敗，換工作後送出，沒有顯示拒絕原因 | 三種瀏覽器都通過，顯示「內容已變更」、沒有選項、沒有寫入，同一份清單的退款照常完成 |
| 3. 只改為 VIEWER 就顯示已變更 | `test_store_role_limits_who_decides_not_what_is_shown`，依次為店長、OPERATOR、VIEWER、店長 | 退款失敗在 VIEWER。訂位通過 | 2 筆通過。狀態都是 `PENDING`、內容相同，只有店長拿得到確認，其他角色送出 403 |

同一原因的其他情境一併處理：

| 情境 | 基準 | 修正版 |
| --- | --- | --- |
| 其餘不符的第二版，以及旅客同意不符。清單仍說旅客已同意或需要裁量，類型不符的從清單消失 | `test_booking_decision_must_still_belong_to_the_confirmed_quote` 另 7 筆、`test_booking_needs_the_original_traveler_consent` 3 筆、`test_refund_decision_must_still_belong_to_the_preview` 另 14 筆失敗 | 24 筆都通過 |
| 旅客身分在同意後撤回，`test_revoked_traveler_identity_is_shown_as_changed` | 訂位失敗，清單仍說旅客已同意。退款通過 | 2 筆通過，都是 `CHANGED`、409、沒有寫入 |
| 原報價本身無法核對，`test_unverifiable_quote_is_counted_without_blocking_the_list` | 2 筆失敗，清單沒有標示有一筆無法核對 | 2 筆通過，回報 `unavailable` 為 1，退款照常完成 |
| 核對途中失去所有店內角色，`test_view_is_refused_without_any_store_role` | 失敗，當時的函式沒有這項參數，不算行為重現 | 通過，拒絕檢視 |

- 前端的識別檢查沒有放寬。Node 案例確認回應的工作與開啟的不同時仍是 `INVALID_DECISION`。「訂位送出被拒後重讀與從清單重開」這一筆
  在基準就通過，因為錯在伺服器回傳的工作。
- 前端只加一項：清單回報 `unavailable` 時顯示筆數，不說目前沒有待辦。
- 訂位的商家入口原本先核對旅客身分，撤回後開啟會是 403，畫面當成商家登入失效。現在顯示已變更。旅客入口與派送的核對不變。
- 清單不等鎖。需求、訂單或付款有變但決策本身相符時，清單仍列原來的原因，開啟後才顯示已變更。

| 執行 | 基準 `ccceef7f` | 修正版 `24f9982a` |
| --- | --- | --- |
| Repository validation | [52059123739](https://github.com/ajoe734/travel-ai-platform/actions/runs/52059123739)，失敗 | [52061131548](https://github.com/ajoe734/travel-ai-platform/actions/runs/52061131548)，成功 |
| 資料庫測試 | 通過 1561、失敗 37 | 通過 1598、失敗 0 |
| 其他 pytest | 通過 7747、失敗 3 | 通過 7750、失敗 0 |
| 瀏覽器 | [52059123509](https://github.com/ajoe734/travel-ai-platform/actions/runs/52059123509)，失敗 | [52061131445](https://github.com/ajoe734/travel-ai-platform/actions/runs/52061131445)，成功 |
| 合成 API 63 筆 | 通過 63、失敗 0、略過 0 | 通過 63、失敗 0、略過 0 |
| 正式 API 102 筆 | 通過 99、失敗 3、略過 0 | 通過 102、失敗 0、略過 0 |
| 實際檢出的合併版 | `7ca5a2ceccf3af228e0b8fab7afce0fa4f72d4fb` | `fb5d489973dd50248a2bca114819f0a68b169db3` |

- 三種瀏覽器在基準都停在換工作的那一輪，缺少同意紀錄的一輪沒有執行到。後者在基準的行為以資料庫案例為準。
- 基準其他 pytest 的 3 筆是新增的兩個單元案例與 `workbench_decisions` 這套 Node 測試，前兩筆只因函式還沒有新參數而失敗。
- 交審的候選只在 `24f9982a` 之後加入本節，執行編號列在 [PR #544](https://github.com/ajoe734/travel-ai-platform/pull/544)。

### 第五次退修：候選 `15afddb0`（Codex）

基準 `304e917f8d980a7dc8b58920a85aa73d2c09a5b3` 只加測試，產品碼與被退的候選 `15afddb035176480d4b3c8cb86b04560e5fce578` 相同。
資料庫案例都在 `test_decisions_http.py`，經正式 HTTP 入口送出。

- **報價換版。** `BookingAuthority` 供商家使用時，內容改取自旅客按下同意時的那一版，以當時的確認紀錄核對版本與雜湊。
  是否仍是目前版本另由 `consented()` 核對。那一版對不上紀錄時為 409 `VERSION_CONFLICT`，說明無法核對。屬於別人時仍是 403。
- **已處理的決策。** `decisions.view` 先核對決策是否屬於這份報價或試算，再看狀態。不屬於時一律為 `CHANGED`，不帶選項、所選項目與決定人。
  是否仍可執行只在待決定時核對。前端也只在已同意、已拒絕或已撤回時顯示決定內容。
- **資格到期。** 取得授權鎖之後與投影最後都重新核對資格。資料庫的據點限制拒絕寫入時，`member_tx` 重新開啟交易核對：
  資格已失效為 403，資格仍在就照原樣拋出，不會蓋掉資料庫授權設定錯誤。

修正版在本機只跑過不需資料庫與瀏覽器的測試。資料庫與瀏覽器的結果以交審候選為準，列在
[PR #544](https://github.com/ajoe734/travel-ai-platform/pull/544)，寫入本節時尚未執行。

| 退修項目 | 測試 | 基準 | 修正版應有的結果 |
| --- | --- | --- | --- |
| 1. 開卡後報價換版 | `test_card_opened_before_the_quote_was_reissued_keeps_the_consented_quote` 6 筆：內容相同、金額、工作、內容、旅客、類型 | 4 筆失敗。金額顯示成未同意的那一版，工作與旅客不同時為 403，內容不同時為 `KeyError`。內容相同與類型不同時通過 | 舊卡 409，重讀為 `CHANGED`，金額與內容仍是旅客同意的那一版，沒有確認也沒有寫入。另一筆退款照常完成 |
| 1. 報價改指同案另一筆訂位 | `test_quote_moved_to_another_booking_does_not_block_that_booking` | 失敗，403 | 原訂位為 `CHANGED`、409，另一筆照常核准 |
| 1. 旅客同意的那一版無法核對 | `test_unverifiable_quote_is_named_without_blocking_the_rest` 3 筆：內容、改寫、缺少確認紀錄 | 3 筆失敗。內容不同時為 `KeyError`，另兩筆只說已變更 | 送出與重讀都是 409 並說明無法核對。清單計入 `unavailable`，另一筆照常完成 |
| 1. 真正的越權 | `test_quote_consented_by_someone_else_is_still_refused` | 通過 | 仍是 403 |
| 2. 已處理的決策不屬於原內容 | `test_decided_refund_of_another_version_is_not_shown_as_the_original` 8 筆、`test_approved_booking_of_another_version_is_not_shown_as_the_original` 4 筆 | 12 筆都失敗，顯示不屬於原內容的決定與決定人 | `CHANGED`，沒有選項、所選項目、決定人與確認。舊卡 409，旅客不能接續，沒有退款或派送 |
| 2 的畫面與 1 的畫面 | STATE-01：第二版另外取得同意後重讀，以及訂位報價換成不同金額 | 三種瀏覽器都失敗，仍顯示「已同意」。停在這一步，報價換版的一輪沒有執行到 | 顯示「內容已變更」，沒有決定內容與下一步，金額仍是 3600 |
| 3. 等鎖期間資格到期 | `test_membership_expiring_while_waiting_for_a_lock_is_refused` 13 筆，退款與訂位分別等預算、案件、決策列與授權鎖 | 13 筆都失敗。6 筆 `TypeError`，3 筆 `InsufficientPrivilege`，4 筆 404 | 403，回應不含受限內容，沒有確認或決定寫入。恢復資格後同一張卡仍可決定 |

`test_database_refusal_is_a_lost_membership_only_when_it_is_gone` 是修正時加入的單元案例，基準沒有。

| 執行 | 基準 `304e917f` |
| --- | --- |
| Repository validation | [52069677373](https://github.com/ajoe734/travel-ai-platform/actions/runs/52069677373)，失敗 |
| 資料庫測試 | 通過 1625、失敗 33 |
| 其他 pytest | 通過 7807、失敗 17 |
| 瀏覽器 | [52069677385](https://github.com/ajoe734/travel-ai-platform/actions/runs/52069677385)，失敗 |
| 合成 API 63 筆 | 通過 63、失敗 0、略過 0 |
| 正式 API 102 筆 | 通過 99、失敗 3、略過 0 |
| 實際檢出的合併版 | `0b1fee75d135fef1e9f20857483094f3bd0f820c`，由 `304e917f` 與 dev `80612611` 合併 |

- 資料庫的 33 筆失敗就是上表各列的合計，沒有其他失敗。
- 其他 pytest 的 17 筆不算行為重現。16 筆是單元案例使用了基準沒有的參數。1 筆是 `workbench_decisions` 的案例數由 12 增為 14，
  基準的登記數還沒更新。

### 驗收對照

| 驗收項 | 證據 | 結果 |
| --- | --- | --- |
| 手機寬度看原因與證據摘要，完成兩種決定，附修正前後 | RWD-320、RWD-390、TOUCH-FLOW、FLOW-01 與上列各表 | 通過 |
| 綁定版本，過期、撤權或內容變更時拒絕 | STATE-01、REVOKE-WRITE、REVOKE-READ、NEG-03、NEG-04。`test_expired_or_changed_content_is_refused_and_shown`、`test_refund_decision_must_still_belong_to_the_preview`、`test_refund_deadline_reached_while_waiting_for_a_lock_is_refused`、`test_booking_decision_must_still_belong_to_the_confirmed_quote`、`test_booking_needs_the_original_traveler_consent`、`test_booking_deadline_reached_while_waiting_for_a_lock_is_refused`、`test_unusable_recorded_revision_requires_new_quote`、`test_wrong_binding_or_confirmation_is_refused`、`test_revoked_or_unauthorized_actor_cannot_decide`、`test_one_mismatched_version_leaves_the_rest_of_the_list_usable`、`test_store_role_limits_who_decides_not_what_is_shown`、`test_revoked_traveler_identity_is_shown_as_changed` | 通過。第五次退修的案例見該節，結果列在 PR |
| 重複送出只受理一次 | TOUCH-FLOW、CUT-REPLY、NEG-01、NEG-05。`test_parallel_submissions_accept_only_one`、`test_decision_is_recorded_once_and_replay_returns_the_same_receipt` | 通過 |
| 鍵盤、縮放與無音訊，三種瀏覽器 | KB-01、ZOOM-100、200、400、AUDIO-03 | 通過 |
| 沿用既有核准流程 | 上節。`test_approved_refund_still_needs_the_traveler_and_runs_once`、`test_withdrawn_authority_stops_the_refund_after_traveler_consent`、`test_automatic_refund_keeps_the_original_flow` | 通過 |
| 同一候選的 CI 與獨立審查 | PR | 交審後執行 |

### 模擬與未執行的範圍

| 範圍 | 狀態 |
| --- | --- |
| 正式 `Application`、核准與售後服務、migration 與 PostgreSQL 16 | 已執行，資料庫是拋棄式 |
| 供應商、收款與退款 | 合成，沒有真實付款、退款或訂位 |
| 期限經過、撤權與角色異動 | 由管理連線改寫紀錄模擬 |
| 手機寬度、觸控與縮放 | 瀏覽器模擬，不是實體手機 |
| 實體手機、輔助科技、真實渠道、正式環境與 Google 設計審查 | **未執行**，由原卡 `VOICE-E2E-TRAVEL-01` 驗收。本節不得登錄為 V1-AT-047 或 V1-AT-060 |

### 仍存在的限制

- 退款要超出自動上限才需要決定。隔離環境須以 `FV1_DEV_REFUND_LIMIT` 調低上限，實機測試前 serve 與 tick 都要設定同一個值。
- 沒有組裝案件服務的入口，清單顯示尚未接通，不會顯示成沒有待辦。DEV-70 的 `phone-acceptance` 也沒有組裝，
  因此實體手機目前**還不能**用它驗證訂位與退款決定，須先在該入口接上案件服務與待決定的合成資料。
- 金額以最小單位顯示，與既有畫面相同，沒有換算。

## 重點原位置與誤登出（DEV-66）

- 接手或交還成立後，在原位置再點三次，仍在原 Thread，該動作只有一筆請求。未送出的回覆與轉接收據都還能使用。
- 轉接回應中斷後，在原位置再點一下不會登出，仍能以原鍵查到同一次轉接，供應商只受理一次。
- 頁面只提供目前租約與登入者可以做的操作。撤權仍登出，衝突仍顯示衝突，伺服器沒有修改。

DEV-65 列出的三個缺陷都由本卡修正。

### 修正方式

| 缺陷 | 修正 |
| --- | --- |
| 一律提供四種操作 | `application.mjs` 的 `threadActions()` 依租約狀態、接手者、會話與寫入權限產生清單。畫面、事件處理與送出都看這份清單 |
| 接手的位置換成其他按鈕 | 目前不能做的操作留在原位但不能按（`aria-disabled`），操作區第一行說明原因，輸入欄保留。焦點留在原按鈕 |
| 結果不明的畫面在原位置出現登出 | `thread-workbench.mjs` 的 `keepPlace()`：重繪後，剛才按下的位置只能是同一個按鈕或沒有按鈕。登出等按鈕會往下移，仍可正常使用 |
| 同一 Thread 還有另一通電話時，再按一次會轉接另一通 | 上一通已轉接後，下一通須由真人重新選擇。這項由鍵盤案例與 Node 測試核對 |

轉接不需要租約，因此只看通話是否可轉接。真人已接手的案件仍由伺服器拒絕（TRANSFER-OWNED）。

### 修正前後

| 項目 | 基準（只加測試） | 修正後 |
| --- | --- | --- |
| 完整 SHA | `00d919fe299369566fcc5ed240dc2f5e6cd1b3d9` | `6421407e48ea01959739531556f1cf594484e3a8` |
| 執行 | [51892774515](https://github.com/ajoe734/travel-ai-platform/actions/runs/51892774515)，失敗 | [51895788696](https://github.com/ajoe734/travel-ai-platform/actions/runs/51895788696)，成功 |
| 正式 API 桌面 78 筆，每種瀏覽器 26 | 通過 78、失敗 0、略過 0 | 通過 78、失敗 0、略過 0 |
| 正式 API 觸控 18 筆，每種瀏覽器 6 | 通過 12、失敗 6、略過 0 | 通過 18、失敗 0、略過 0 |
| 合成 API 63 筆，每種瀏覽器 21 | 通過 63、失敗 0、略過 0 | 通過 63、失敗 0、略過 0 |

基準的產品碼與起點 `18d894d3606e757fefe86289748ccd96cdf9c959` 相同。候選的執行編號列在 PR。

| 重現 | 基準的實際結果 | 修正後 |
| --- | --- | --- |
| 接手成立後重點 | 三種瀏覽器都是 `claim` 200、403，登出 | 三次都落在原按鈕，`claim` 只有一筆 200 |
| 交還成立後重點 | 三種瀏覽器都是 `release` 200、409，離開 Thread | 三次都落在原按鈕，`release` 只有一筆 200 |
| 轉接中斷後重點 | **只有 Chromium 重現登出**，自然位置與對準位置都落在登出按鈕 | 三種瀏覽器都落在按鈕以外，以原鍵查到 `REQUESTED` |

- 基準在 Firefox 與 WebKit 的 TOUCH-LATE 失敗是測試座標的問題，不算缺陷重現：頁面捲到底後，送出位置比登出低 6 px。
  兩者的登出都在 281–327，與轉接按鈕的範圍重疊，但沒有實際點到。
- 第一個修正版 `0604bcf75dd37776731c95dcc359218f5d3f7e2b` 的
  [51893362004](https://github.com/ajoe734/travel-ai-platform/actions/runs/51893362004) 為 93／96，三筆失敗也是同一個座標問題。
  `6421407e` 只改測試，送出位置為 316，落在登出原本的範圍內。登出已移到 364 以下。

### 撤權、他人持有與競爭衝突

`threads.py` 沒有修改。`test_claim_separates_missing_authority_from_lease_conflicts` 以正式的事件判定逐項核對接手：

| 情境 | 回應 | 頁面 |
| --- | --- | --- |
| epoch 有效，沒有認領證據、證據屬於他人或前一個 epoch | 403 `SCOPE_DENIED` | 登出 |
| epoch 有效且有認領證據，但本人或他人已接手、已交還 | 409 `THREAD_CONFLICT` | 顯示衝突，可重試 |
| epoch 過期，不論證據 | 409 `THREAD_CONFLICT` | 同上 |

- 租約每次變動都會推進 epoch，因此停在舊畫面的重複接手一律是 409，不會登出。基準的 403 來自頁面以新 epoch 再次提出接手，
  現在頁面不再提供。
- STATE-01 改寫：頁面不提供不合法的操作，改以舊畫面與直接送出兩種方式核對上表，全部沒有寫入。
- 登入或據點撤權仍清空畫面並登出（REVOKE-WRITE、REVOKE-READ、REVOKE-SESSION、SCOPE-01，沒有修改）。

### 驗收對照

| 驗收項 | 證據 | 結果 |
| --- | --- | --- |
| 接手或交還成立後重點原位置 | TOUCH-AGAIN、KB-01、`thread_workbench_dom.test.mjs` | 通過 |
| 轉接中斷後重點原位置，以原鍵查核 | TOUCH-LATE、TOUCH-CUT、CUT-TRANSFER | 通過 |
| 依租約與權限提供操作，保留撤權、衝突與過期 epoch 的拒絕 | `thread_timeline.test.mjs` 的狀態對照、STATE-01、RACE-01、REVOKE 各案例、上節的 pytest | 通過 |
| 三種瀏覽器觸控 18、桌面 78、合成 63，逐項核對 | 上表的執行，由 `workbench-browser.yml` 逐筆核對，沒有修改工作流程 | 通過 |
| DOM、應用層與儲存庫驗證 | 下表 | 見下表 |
| 同一候選的獨立審查與 CI | PR | 交審後執行 |

| 檢查 | 版本 | 結果 |
| --- | --- | --- |
| 三套 Node 測試 | 修正後 | 168 項通過、0 失敗、0 略過。新增 4 項。同一組測試在起點的產品碼失敗 13 項 |
| `pytest tests/full_v1/application/test_threads.py tests/full_v1_interaction` | 修正後，本機 | 920 項通過，退出碼 0 |
| `python3 scripts/validate_repository.py` | 修正後，本機 | 退出碼 0 |
| `pytest tests --ignore=tests/db`，完整 | 本機 | **沒有完成**，到 590 秒上限中止，退出碼 124。以 PR 的 Repository validation 為準 |

### 模擬與未執行的範圍

| 範圍 | 狀態 |
| --- | --- |
| 正式 `Application`、`ThreadRuntime`、migration 與 PostgreSQL 16 | 已執行，資料庫是拋棄式 |
| 三種瀏覽器引擎與單指觸控 | 模擬，不是實體手機 |
| 登入、收件匣認領、供應商、PBX 與連線中斷 | 替身 |
| 實體手機、輔助科技、真實渠道、實際通話、正式環境與 Google 設計審查 | **未執行**，由原卡 `VOICE-E2E-TRAVEL-01` 驗收 |

### 仍存在的限制

- 真實收件匣沒有認領紀錄時，接手為 403，頁面會登出。這是伺服器的拒絕，沒有改成衝突。
- 租約停在 `AI_RESUME_PENDING` 而續辦沒有完成時，頁面沒有恢復 AI 的入口。先前按交還也只會得到 409。
- [時間線消費契約](../../../specs/full_v1/application/timeline.md)仍寫接手可由 `AI_ACTIVE` 直接成立，也仍寫 `/v1/context`
  沒有 `actor_id`，都與正式程式不符。該檔不在本卡範圍，需另行更正。

## 窄螢幕觸控與連點（DEV-65）

本節是 DEV-65 當時的結果，保留原文。三個缺陷與 TOUCH-LATE、TOUCH-AGAIN 的內容已由 DEV-66 更新。

- 三種瀏覽器在 320×568 的觸控環境，都能只用觸控完成接手、回覆、轉接查核與交還。
- 轉接受理後回應中斷，連點四下只有一筆轉接，供應商替身只受理一次。以原鍵查到結果之前，畫面沒有顯示成功。
- 查出三個觸控下容易發生的產品缺陷，**尚未修正**，需要的修改路徑不在本卡範圍，見「查出而未修正的缺陷」。

產品碼沒有修改，與起點 `32bdeb0fe8e3dd71d085df2a8d73ca75feaa1fb2` 相同。

### 環境與事件來源

`playwright.api.config.mjs` 為每種瀏覽器各加一個 `-touch` 專案，只執行 `TOUCH-` 案例。原有專案的名稱與 26 個桌面案例不變。

| 專案 | 設定 | 觸控一次實際派送的事件 |
| --- | --- | --- |
| `chromium-touch`（161.0.8219.4） | 320×568、DPR 2、`hasTouch`、`isMobile` | `pointerdown(touch)`、`touchstart`、`touchend`、`click(touch)` |
| `firefox-touch`（162.0.1） | 同上 | 同上 |
| `webkit-touch`（27.2） | 同上 | 前三項相同，`click` 的 `pointerType` 是 `mouse` |

- 案例核對每次觸控都有單指的 `touchstart`、`touchend` 與 `click`，`isTrusted` 為真，而且都落在指定按鈕。
  滑鼠點擊沒有 touch 事件，未啟用 `hasTouch` 的環境不能 `tap`。
- Thread 畫面的 10 個按鈕都能完整捲入畫面，中心與四邊內側都點得到自己，最矮的是 46 px。頁面沒有水平捲動。

### 案例與結果

「連點」是連續觸控四下。請求先停在瀏覽器，四下都落在按鈕之後才放行，因此每一下都早於結果。

| 編號 | 內容 | 核對結果 |
| --- | --- | --- |
| TOUCH-ENV | 上述環境、事件來源與按鈕可操作範圍 | 三種瀏覽器一致 |
| TOUCH-FLOW | 接手、回覆、轉接、三次查核與交還全部連點 | 每種寫入各送出一次。回覆與待送各一筆，轉接一筆且為 `CONNECTED`，供應商受理一次 |
| TOUCH-CUT | 轉接受理後回應中斷。連點重新查核，再接手並查到接通 | 查核都帶原鍵且不寫入，晚到的原請求為 409。轉接一筆，供應商受理一次 |
| TOUCH-LOST | 轉接沒有送達。連點查核後連點再次送出 | 查核不重送。再次送出只有一個請求，沿用原鍵，供應商受理一次 |
| TOUCH-LATE | 回覆、轉接、轉接中斷、查核與再次送出，重繪後在同一位置再點一下 | 都沒有多送出寫入請求，資料庫不變。落點寫入結果檔 |
| TOUCH-AGAIN | 接手或交還成立後，再點仍在的同一按鈕 | **核對的是目前的缺陷。** 資料庫不變，但畫面離開 Thread |

唯讀查核在連點時可能送出多次，不影響資料。

### 查出而未修正的缺陷

| 缺陷 | 重現 | 原因 | 需要增補的路徑 |
| --- | --- | --- | --- |
| 接手成立後再點一次接手，員工被登出 | TOUCH-AGAIN，三種瀏覽器都發生。第二次 `claim` 為 403，畫面顯示「工作階段已被收回」並清空，未送出的輸入與轉接收據一起消失 | 頁面不看租約狀態，一律提供四種操作。伺服器先核對接手證據才核對租約狀態，證據不符時回 403，頁面視為撤權 | `clients/full_v1/application.mjs` 第 114 行的 `actions` 或 `thread-workbench.mjs`，以及 `services/application/threads.py` 的 `claim` |
| 交還成立後再點一次交還，畫面換成 `THREAD_CONFLICT` | TOUCH-AGAIN，三種瀏覽器都發生。第二次 `release` 為 409，按重試可回到 Thread | 同上，頁面仍提供交還 | `clients/full_v1/application.mjs` 或 `thread-workbench.mjs` |
| 轉接回應中斷後，連點的最後一下可能點到「登出」 | TOUCH-LATE 的「轉接後中斷」，只在 Chromium 落在 `logout-btn`。落點隨版面而變，不是固定斷言 | 結果不明的畫面很短，登出按鈕移到原本轉接按鈕的位置。登出會清掉原鍵，之後無法在頁面查核這次轉接 | `clients/full_v1/thread-workbench.mjs` |

- 三者都沒有產生第二筆寫入，也沒有把未確認的結果顯示成成功。
- 第一項的 403 來自測試的接手證據替身：它只有 epoch 3 的認領紀錄。真實收件匣或 PBX 對重複認領的回應尚未核實，若提供
  epoch 4 的有效證據，租約狀態檢查會回 409。
- 修正後 TOUCH-AGAIN 會失敗，屆時改為核對畫面留在原 Thread。

### 執行紀錄

| 版本 | 執行 | 結果 |
| --- | --- | --- |
| `2ecf11ea176eca3fa2a35c01e2ba89f789e1e8ca`，首輪實測 | [51883002425](https://github.com/ajoe734/travel-ai-platform/actions/runs/51883002425) | 觸控 10／15。失敗是測試寫法：誤以為 Firefox 不支援 `isMobile`、沒有容許小數像素、假設點在文字上一定有一個 `click`。另有接手後多送出一次 `claim` 的產品現象 |
| `3cb331e96193d5b4ed865b37e02ff81ea1662bb2`，保留的失敗案例 | [51884484416](https://github.com/ajoe734/travel-ai-platform/actions/runs/51884484416) | 觸控 12／15。三筆失敗都是 TOUCH-LATE 對接手與交還的斷言，就是上表前兩項缺陷 |
| `bf340b9d2736b8bac3ff2baaebe0116bc1d0f99a`，案例定案 | [51886146199](https://github.com/ajoe734/travel-ai-platform/actions/runs/51886146199) | 正式 API 96／96：桌面各 26、觸控各 6。合成 API 63／63。沒有失敗、略過、重試或漏跑 |

三次執行的桌面 78 筆與合成 API 63 筆都通過。`bf340b9d` 之後只有本文件的提交，候選 SHA 的執行編號列在 PR。

### 驗收對照

| 驗收項 | 位置 | 證據 |
| --- | --- | --- |
| 窄螢幕以實際 tap 完成接手與轉接查核，核對事件來源與可操作範圍 | `api.spec.mjs` 的 `tap()`、`touched()` | TOUCH-ENV、TOUCH-FLOW、TOUCH-CUT |
| 正式 Application 與隔離 PostgreSQL 重現受理後中斷，以原鍵查核，供應商只受理一次 | `api_server.py` 的 `cut()`、`provider()`，沒有修改 | TOUCH-CUT |
| 連點沒有第二筆轉接或重複交付，未確認時不顯示成功 | `tapRapidly()`、`unconfirmed()` | TOUCH-FLOW、TOUCH-CUT、TOUCH-LOST、TOUCH-LATE |
| 工作流程逐筆核對瀏覽器與觸控案例，保留桌面案例 | `workbench-browser.yml` 的 `REQUIRED_TOUCH_CASES` 與檢查程式 | 上表的執行，另見「防止漏跑」 |
| 同一候選的收據，列出模擬與實機的差異 | 本節 | 候選執行與獨審列在 PR |

### 瀏覽器模擬與實體裝置的差異

| 項目 | 本卡實際執行 | 仍須實機驗收 |
| --- | --- | --- |
| 觸控來源 | 自動化介面在指定座標送出單指觸控 | 手指的接觸面積、誤觸、長按、滑動與雙擊縮放 |
| 瀏覽器 | Linux 主機上的三種引擎，套用行動版面 | iPhone 的 Safari、Android 的 Chrome 與各廠牌瀏覽器 |
| 畫面 | 固定 320×568，沒有瀏覽器工具列 | 螢幕鍵盤遮擋、瀏海與安全區域、直橫切換、單手操作 |
| 輸入 | 觸控取得焦點後直接插入文字 | 螢幕鍵盤與中文輸入法 |
| 網路與電話 | 由測試主機中斷回應，供應商與 PBX 是替身 | 行動網路切換、實際通話與媒體 |

實機項目都**未執行**，由原卡 `VOICE-E2E-TRAVEL-01` 驗收。沒有撥號、發訊、交易或部署。

## 轉接先提交再外呼（DEV-64）

- 轉接現在先提交完整操作，再於交易外呼叫供應商。提交失敗時供應商受理零次，同一鍵可以由真人再送。
- 供應商已受理而結果沒有落帳時，以原鍵查核就能補回唯一的對應，之後的響鈴、接通與失敗都能入帳。
- 供應商沒有紀錄時維持尚未查到。同一鍵不會外呼第二次，程序重建後也一樣。

供應商、WebRTC、PBX 結果與登入都是合成資料，沒有真實媒體、撥號或交易。Gateway 邊界是程序內的契約實作，**真實供應商是否能
以原鍵去重與查詢尚未核實**。契約與各中斷位置的結果見[時間線消費契約](../../../specs/full_v1/application/timeline.md)的
「提交與外呼的順序」。

### 修正前後

三個故障都從正式 HTTP 入口注入，使用 PostgreSQL 16 與正式 migration。

| 故障位置 | 起點 `4ed354e3f727a912db01eee615df98748397363e` | 產品提交 `326cfa9c6bb19ff41d726f702e82568bf2e13af7` |
| --- | --- | --- |
| 首次提交前 | 失敗。供應商在提交前就已受理 | 供應商受理 0 次，租戶資料不變，同一鍵再送成立 |
| 供應商已受理，回應遺失 | 失敗。本地沒有任何紀錄 | 查核補回 `REQUESTED`，之後 `RINGING`、`FAILED` 入帳 |
| 供應商已受理，落帳提交失敗 | 失敗。本地沒有任何紀錄 | 同上 |

| 執行 | 版本 | 結果 |
| --- | --- | --- |
| [51868062302](https://github.com/ajoe734/travel-ai-platform/actions/runs/51868062302) | 起點，原有案例 | 資料庫 1493、其他 7436 項通過。原案例斷言的就是缺陷：供應商受理一次，本地零筆，查核一直沒有結果 |
| [51869947346](https://github.com/ajoe734/travel-ai-platform/actions/runs/51869947346) | `766f59892bef4b3baa67ae3014418514a1f0be75`，只加測試 | **資料庫工作由本卡取消，不是完整回歸。** 取消前三個故障與另外四個新案例為 `FAILED`，原有七項通過。其他測試通過 7434、失敗 8，失敗原因是舊碼沒有新介面，不算缺陷重現 |
| [51869960254](https://github.com/ajoe734/travel-ai-platform/actions/runs/51869960254) | 產品提交 | 資料庫 1506、其他 7442 項通過，沒有失敗或略過 |
| [51869947283](https://github.com/ajoe734/travel-ai-platform/actions/runs/51869947283) | `766f59892bef4b3baa67ae3014418514a1f0be75`，產品碼與起點相同，瀏覽器 | 合成 API 63／63，正式 API 78／78。舊版 HALF-TRANSFER 斷言的就是缺陷：供應商受理一次、本地零筆，再送兩次都是 503 |
| [51869960253](https://github.com/ajoe734/travel-ai-platform/actions/runs/51869960253)、[51872247495](https://github.com/ajoe734/travel-ai-platform/actions/runs/51872247495) | 產品提交與 `ef41f63770caa9916cfccb454750cc10d1f4729f`，瀏覽器，案例未改 | 合成 API 63／63。正式 API 75／78，三筆失敗都是各瀏覽器的舊版 HALF-TRANSFER |
| [51875980607](https://github.com/ajoe734/travel-ai-platform/actions/runs/51875980607) | `60fba4fff5bc49571adbd2906dd5dbec909c9f19`，改寫案例，產品碼與 `ef41f637` 相同，瀏覽器 | 合成 API 63／63，正式 API 78／78，三種瀏覽器各 21 與 26 筆，沒有失敗、略過或漏跑 |
| [51875980546](https://github.com/ajoe734/travel-ai-platform/actions/runs/51875980546) | 同上 | 資料庫 1507、其他 7442 項通過，沒有失敗或略過 |

- 取消的原因：舊碼在交易內外呼，`test_provider_report_may_precede_the_result_record` 於同一執行緒另開交易等同一把鎖而
  無限等待。案例已加上 5 秒的鎖等待上限。
- HALF-TRANSFER 已改寫，編號不變，工作流程與必要清單沒有修改。改寫後的案例沒有在舊產品碼上執行。測試主機原本不論供應商
  是否受理都讓下一次交易失敗，現在改用資料庫測試的 `lose_commit()`，分成兩段：
  - `INTENT`：外呼前提交失敗。供應商受理 0 次，查核不寫入。真人以同一鍵再送後成立，供應商受理 1 次，晚到的原請求為 409。
  - `RESULT`：供應商受理後落帳失敗。以原鍵查核補回唯一一筆對應，晚到的原請求為 409 且不寫入，之後響鈴與接通入帳，
    供應商始終只受理 1 次。
- PBX 結果的替身改用供應商實際受理的編號，不再依賴回應內容，因此回應遺失時也能回報。

### 驗收對照

以下案例沒有另外註明時，都在 `tests/db/full_v1_acceptance/test_transfer_attempt_http.py`。

| 驗收項 | 原始碼位置 | 證據 |
| --- | --- | --- |
| 正式 HTTP 入口重現並保存前後結果 | 上表 | `test_provider_accepted_but_local_commit_failed` 的三種故障 |
| 外呼前已提交租戶、通話、目的地與原鍵 | `gateway_store.py` 的 `prepare_transfer()` | `test_operation_is_durable_before_provider_io` 在供應商端以另一條連線讀到完整操作，外呼期間沒有持鎖 |
| 以原鍵查核並補回唯一對應，證據不足維持不明 | `gateway.py` 的 `reconcile_transfer()`、`gateway_store.py` 的 `link_transfer()`、`threads.py` 的 `transfer_evidence()` | `test_only_an_authoritative_provider_answer_resolves_unknown`、`test_provider_result_is_linked_once_and_only_to_its_operation`（`test_gateway_transfer_resolution.py`） |
| 並行、重播、回應中斷與程序重建不重複外呼 | `voice_repository.create_transfer_from_active()`，沒有修改 | `test_same_key_in_parallel_creates_one_attempt`、`test_intent_committed_but_unconfirmed_is_never_dispatched`、`test_restart_never_repeats_an_accepted_transfer` |
| 他店、其他通話、其他目的地與撤權都拒絕 | `transfer_evidence.py`、`GatewayStore._lock()` | `test_key_is_bound_to_its_destination`、`test_revoked_call_can_neither_send_nor_settle`、`test_revoked_call_never_reaches_the_provider`、`test_transfer_key_cannot_move_to_another_call` |
| 接通、交還、停寫與失聯 | 同上 | `test_transfer_after_handback`、`test_stopped_channel_still_settles_and_blocks_rollback`、`test_caller_hangs_up_before_the_result_is_recorded`。`test_gateway_handback_atomicity.py`、`test_travel_gateway_pg.py` 與 `test_canary_thread_gate.py` 沒有修改斷言 |
| 三種瀏覽器從正式頁面核對上述兩處提交失敗 | `api_server.py` 的 `lose_commit()` 與 `pbx()` | `api.spec.mjs` 的 HALF-TRANSFER。CUT、LOST、LATE、RETRY、DOUBT-TRANSFER 沒有修改 |
| 移除交易內外呼 | `gateway.py` 的 `request_transfer()` 是 `boundary.request_transfer` 唯一的產品呼叫端，`threads.py` 是 `TravelGateway.request_transfer` 唯一的產品呼叫端 | `test_transfer_is_requested_once_between_two_commits`（`test_travel_gateway.py`） |

### 模擬與未執行的範圍

| 範圍 | 狀態 |
| --- | --- |
| 正式 HTTP 入口、`ThreadRuntime`、`TravelGateway`、`GatewayStore`、migration 與 PostgreSQL 16 | 已執行正式程式，資料庫是拋棄式 |
| Chromium、Firefox、WebKit 引擎 | 已在 Linux 主機執行，不是 Safari 或實機 |
| 登入、供應商受理與查詢、PBX 響鈴與接通、連線中斷 | 模擬。「接通」是測試主機送入的結果，沒有實際通話 |
| 真實供應商以原鍵去重與查詢 | **未執行** |
| 真實電話或 WebRTC 媒體的轉接、接通、掛斷與錄音 | **未執行** |
| 實機、輔助科技與正式環境 | **未執行** |

未執行的項目由原卡 `VOICE-E2E-TRAVEL-01` 驗收，本卡的結果不能代替。

### 原卡版本的補跑

原卡候選 `867d35bb051211f51088048266e9557c6a30ea83` 不含本卡修正，以下結果只屬於該版本：

| 項目 | 環境 | 結果 |
| --- | --- | --- |
| 先前缺 `psycopg` 而無法收集的 `test_cross_channel_knowledge.py`、`source_context/test_knowledge.py`、`test_travel_tools.py` | `git archive` 的隔離副本，Python 3.12、psycopg 3.2.3，不需資料庫 | 66 項通過，退出碼 0 |
| 知識、RAGFlow 與收據檢核的相關測試，含上列三檔 | 同上 | 797 項通過，退出碼 0 |
| `pytest tests/db -v` | 該 SHA 既有的 [51232252442](https://github.com/ajoe734/travel-ai-platform/actions/runs/51232252442)，PostgreSQL 16。本卡讀取日誌，沒有重跑 | 1350 項通過，沒有失敗或略過 |
| `pytest tests --ignore=tests/db -v` | 同一次執行 | 6482 項通過，沒有失敗或略過 |

## 轉接的查核與再送（DEV-63）

本節是 DEV-63 當時的結果。HALF-TRANSFER 描述的提交順序已由 DEV-64 取代。


- 轉接的回應中斷後，三種瀏覽器按一次重新查核就能看到這次轉接的實際狀態，並恢復其他操作。轉接只送出一次。
- 請求沒有送達時顯示尚未查到，反覆查核不會重送。真人按下再次送出後使用同一把鍵，資料庫只有一筆轉接，
  供應商端只受理一次，晚到的原請求為 409。
- 供應商已受理但本地沒有提交，或轉接紀錄互相矛盾時，頁面維持尚未查到，不顯示成功、失敗或未送出。

| 項目 | 基準（只加測試） | 修正後 |
| --- | --- | --- |
| 完整 SHA | `884c9f6347144d78ac11839efa2ec0a45e83ca16` | `df9a0c11d852ef13ad690cadc013e144ea9a48d2` |
| 執行 | [51861336120](https://github.com/ajoe734/travel-ai-platform/actions/runs/51861336120) | [51861354231](https://github.com/ajoe734/travel-ai-platform/actions/runs/51861354231) |
| 正式 API，每種瀏覽器 | 通過 18、失敗 8 | 通過 26、失敗 0 |
| 正式 API，合計 | 78 筆：通過 54、失敗 24、略過 0 | 78 筆：通過 78、失敗 0、略過 0 |
| 合成 API，每種瀏覽器 | 通過 19、失敗 2 | 通過 21、失敗 0 |
| 合成 API，合計 | 63 筆：通過 57、失敗 6、略過 0 | 63 筆：通過 63、失敗 0、略過 0 |

基準的 `clients/`、`services/`、`db/repository/` 與起點 `f0be4d99666a7e1fe8ea3f2c9ce23877144c2836` 完全相同。起點自己的
執行 [51859349872](https://github.com/ajoe734/travel-ai-platform/actions/runs/51859349872) 成功，其中舊版 CUT-TRANSFER 核對的
正是缺陷本身：資料庫已有 `REQUESTED`，查核三次後畫面仍沒有任何操作按鈕。候選本身的執行編號列在 PR。

| 編號 | 內容 | 基準的實際結果 | 修正後的資料庫 |
| --- | --- | --- | --- |
| CUT-TRANSFER（改寫） | 提交後中斷，以原鍵查到 `REQUESTED` 後接手，再查核到接通。其他 Case、其他會話、未知的鍵與他店都查不到 | `voice_transfer.id` 不是送出的鍵，無法查核 | 轉接一筆，`CONNECTED` |
| LOST-TRANSFER | 請求沒有送達，查核三次後由真人再送，晚到的原請求為 409 | 一直停在結果尚未確認，沒有再送入口 | 轉接一筆 |
| LATE-TRANSFER | 再送前原請求已到達。再送得到 409，畫面顯示查到的狀態而不是衝突 | 同上 | 轉接一筆 |
| RETRY-TRANSFER | 查明為 `FAILED` 後晚到的原請求為 409，真人再次轉接使用新鍵並成立 | 同上 | `FAILED`、`REQUESTED` 各一筆，供應商受理兩次 |
| HALF-TRANSFER | 供應商受理後本地交易提交失敗，再送兩次都是 503 | 同上 | 沒有轉接，供應商受理一次 |
| DOUBT-TRANSFER | 尚未接通的轉接卻有接通事件，查核沒有狀態，再送為 409 | 同上 | 內容不變 |
| FLOW-01、SHAPE-01（加嚴） | 轉接的鍵就是 `attempt_id`。另比對缺少鍵、鍵格式錯誤、重送與三種查不到的查核 | 正式 API 接受沒有鍵的轉接，`attempt_id` 另行產生 | 不適用 |
| NEG-02（改寫）、NEG-07（合成 API） | 查到與查不到兩種畫面的焦點、320 px 重排與再送 | 停在結果尚未確認 | 不適用 |

正式 PostgreSQL 的回歸在 `tests/db/full_v1_acceptance/test_transfer_attempt_http.py`：鍵缺少或格式錯誤為 400，
轉接中、`FAILED` 後與另一通電話使用同一鍵都是 409，所有租戶資料表的內容雜湊不變。兩個相同請求並行時只成立一筆。
同據點的其他 Thread、Case、通話與他店都查不到。

| 正式驗證（同一 SHA） | 基準 [51861336185](https://github.com/ajoe734/travel-ai-platform/actions/runs/51861336185) | 修正後 [51861354198](https://github.com/ajoe734/travel-ai-platform/actions/runs/51861354198) |
| --- | --- | --- |
| `pytest tests/db -v`（PostgreSQL 16） | 通過 1482、失敗 11 | 通過 1493、失敗 0 |
| `pytest tests --ignore=tests/db -v` | 通過 7426、失敗 10 | 通過 7436、失敗 0 |

兩次都沒有略過。基準的 21 項失敗都是新增或改為核對鍵的案例，其中 4 項因舊函式沒有 `attempt_id` 參數而失敗。
Node 測試 164 項通過，新增的 13 項在起點的產品碼全部失敗。

契約見[時間線消費契約](../../../specs/full_v1/application/timeline.md)的「轉接的查核與再送」，仍存在的限制也列在該節。

### 驗收對照

| 驗收項 | 原始碼位置 | 證據 |
| --- | --- | --- |
| 必須帶標準 UUID 的鍵，該鍵就是 `voice_transfer.id` 與 `attempt_id` | `threads.py` 的 `_KEYED` 與 `workbench()`、`gateway.py` 與 `service.py` 的 `request_transfer()` | `test_transfer_requires_a_standard_key_before_any_connection`、`test_transfer_key_identifies_exactly_one_attempt`、FLOW-01、SHAPE-01 |
| 同一鍵只成立一筆，後到者 409 且沒有寫入 | `voice_repository.create_transfer_from_active()` | 同上，另有 `test_transfer_key_cannot_move_to_another_call`、`test_same_key_in_parallel_creates_one_attempt` |
| 回應中斷後查到實際狀態並恢復操作 | `thread-workbench.mjs` 的 `checkTransfer()` | CUT-TRANSFER、NEG-02 |
| 沒有送達時由真人以同一鍵再送 | `interaction.mjs` 的 `resend()` | LOST-TRANSFER、LATE-TRANSFER、NEG-07 |
| 結果不明時不顯示成功、失敗或未送出，401 與 403 清空資料 | `gateway.py` 的 `request_transfer()`、`renderUnresolved()` | HALF-TRANSFER、DOUBT-TRANSFER、`test_provider_accepted_but_local_commit_failed`、`thread_workbench_dom.test.mjs` |
| `FAILED` 後再次轉接換新鍵 | `interaction.mjs` 的 `submit()` | RETRY-TRANSFER |
| 其他 Thread、Case、通話與租戶查不到 | `transfer_evidence.py`，沒有修改 | `test_transfer_key_is_only_visible_in_its_own_scope`、CUT-TRANSFER |
| 三種瀏覽器逐筆通過 | `workbench-browser.yml` 的必要清單 | 上表的執行 |

呼叫供應商後的錯誤原本依例外種類回應。`HandoffIsolationError` 不屬於 `VoiceError`，起點沒有處理而中斷請求，由 WSGI
伺服器回 500，沒有錯誤格式與 trace。頁面把 5xx 視為結果不明，所以沒有誤判成未送出。現在統一回 503。

## 併入 Work 的查核與租約衝突（DEV-62）

- 併入 Work（`take-over`）的回應中斷後，三種瀏覽器都能查核到原操作並回到原 Thread，接著可以交還 AI。
  `take-over` 只送出一次，資料庫只有一筆 `work.taken_over`。
- 併入 Work、恢復 AI 前租約已變動，或同一通話已在轉接中時，頁面顯示衝突，不再登出，也沒有寫入。

| 項目 | 基準（只加測試） | 修正後 |
| --- | --- | --- |
| 完整 SHA | `7cd6033cd10874a13d4697755ed5f37ba2da82a8` | `86fdea7ae86cfc18ca524fee6478adb89404b2ff` |
| 執行 | [51851660194](https://github.com/ajoe734/travel-ai-platform/actions/runs/51851660194) | [51852643142](https://github.com/ajoe734/travel-ai-platform/actions/runs/51852643142) |
| 正式 API，每種瀏覽器 | 通過 15、失敗 6 | 通過 21、失敗 0 |
| 正式 API，合計 | 63 筆：通過 45、失敗 18、略過 0 | 63 筆：通過 63、失敗 0、略過 0 |
| 合成 API，每種瀏覽器 | 通過 19、失敗 1 | 通過 20、失敗 0 |
| 合成 API，合計 | 60 筆：通過 57、失敗 3、略過 0 | 60 筆：通過 60、失敗 0、略過 0 |

基準的 `clients/`、`services/` 與起點 `8b1da152784dc50cc722f85ad99254063d0dad46` 完全相同。起點自己的執行
[51850420915](https://github.com/ajoe734/travel-ai-platform/actions/runs/51850420915) 兩個工作都成功，基準的失敗都來自
這次新增或加嚴的案例。候選本身的執行編號列在 PR。

| 編號 | 內容 | 基準的實際結果 | 修正後的資料庫 |
| --- | --- | --- | --- |
| CUT-TAKEOVER（加嚴） | 提交後中斷，按一次重新查核回到 Thread，再交還 AI。同事以相同欄位查核為未驗證，原內容重送為 409 | 一直停在「Work 操作查核中」 | 查核後 `work.taken_over` 一筆，交還後另有 `work.returned_to_ai` 一筆 |
| LOST-TAKEOVER | 請求沒有送達。反覆查核都顯示尚未查到與接手原因，按下再次送出後才有第二個請求，晚到的原請求為 409 | 同上，也沒有「尚未查到」 | `work.taken_over` 一筆，案件版次 1 |
| MOVED-TAKEOVER | `take-over` 送達前，另一工作階段先交還 | 403，頁面登出 | `work.taken_over` 零筆，案件版次 0 |
| MOVED-RETURN | `return-to-ai` 送達前，另一工作階段先完成恢復 | 403，頁面登出 | 接手與恢復各一筆，案件版次 2 |
| TRANSFER-BUSY | 兩位員工先後對同一通話提出轉接 | 後到者 403，頁面登出 | 轉接一筆，仍為 `REQUESTED` |
| SHAPE-01（加嚴） | 多比對新查核動作、上述 409、錯誤代碼與查核結論的值 | 新動作 404，三種衝突為 403 | 不適用 |
| NEG-06（合成 API） | 查核暫時失敗與尚未查到都保留原因與焦點，只有真人能再送 | 停在查核中 | 不適用 |

查核只看登入者本人的原事件，契約見[應用入口契約](../../../specs/full_v1/application/README.md)的 `takeover-evidence` 與
[時間線消費契約](../../../specs/full_v1/application/timeline.md)的「續辦 Work 的查核」。正式 PostgreSQL 的回歸在
`tests/db/full_v1_application/test_work_takeover_evidence.py`：他人、他店、錯誤 attempt 或 epoch、重複與矛盾事件都未驗證且
不寫入，兩個相同的 `take-over` 並行時一個 200、一個 409，撤權、唯讀與他店維持原本的 403、404。
同一 SHA 的 [51852643147](https://github.com/ajoe734/travel-ai-platform/actions/runs/51852643147) 三個工作都成功，
資料庫測試 1487 項、其餘測試 7428 項通過，沒有失敗或略過。
`thread_workbench_dom.test.mjs` 新增 7 項，在起點的產品碼全部失敗，修正後通過。

## 正式 API 與 PostgreSQL（DEV-61）

本節是 DEV-61 當時的結果，保留原數字。狀態碼與已知限制已依 DEV-62 更新。

### 結論

- 三種瀏覽器都以正式 API 完成登入、開啟 Thread、接手、回覆、轉接查核與交還，逐步查表的筆數與版次都符合。
- 回應在提交後中斷、兩人搶接手、他店登入、撤權與缺少寫入權限，都沒有多餘寫入。
- 查出兩個產品缺陷並已修正，另修正合成伺服器與正式 API 的差異。

| 項目 | 基準（產品碼未改） | 修正後 |
| --- | --- | --- |
| 完整 SHA | `c5f8f9624f530d9372d73d6c722c64eb6ebd5963` | `dc43d43b7f8a96686d4187f66d37a14b303b7c45` |
| 執行 | [51842699125](https://github.com/ajoe734/travel-ai-platform/actions/runs/51842699125) | [51844263107](https://github.com/ajoe734/travel-ai-platform/actions/runs/51844263107) |
| Chromium 161.0.8219.4 | 通過 14、失敗 3 | 通過 17、失敗 0 |
| Firefox 162.0.1 | 通過 14、失敗 3 | 通過 17、失敗 0 |
| WebKit 27.2 | 通過 14、失敗 3 | 通過 17、失敗 0 |
| 合計 | 51 筆：通過 42、失敗 9、略過 0 | 51 筆：通過 51、失敗 0、略過 0 |
| 合成 API 案例 | 57 筆通過 | 57 筆通過，`workbench.spec.mjs` 沒有修改 |

基準的 `clients/`、`services/` 與 `server.mjs` 和起點 `3f1ff14d37a08605046ae3b3f09ade5a238012db` 完全相同。更早的
[51841338063](https://github.com/ajoe734/travel-ai-platform/actions/runs/51841338063) 另有測試本身的等待條件與
預期狀態碼錯誤，不作為基準。候選在 SHAPE-01 多比對一個拒絕情境，執行編號列在 PR。

### 案例

每個案例各起一個主機程序與一組新據點，結束時的資料庫紀錄存為結果檔的 `database.json`。

| 編號 | 內容 | 基準 | 修正後 |
| --- | --- | --- | --- |
| SRC-01 | 頁面檔案雜湊等於 repo，主機只監聽 `127.0.0.1`。應用連線登入為 `eng02_test_app_user`，以 `app_role` 執行，沒有管理權限。頁面沒有憑證，未登入時回 401 | 通過 | 通過 |
| FLOW-01 | 接手、回覆、轉接查核、交還的完整流程，逐步查表 | 失敗 | 通過 |
| CUT-REPLY、CLAIM、TAKEOVER、RELEASE、RETURN、TRANSFER | 六種寫入各在伺服器提交後中斷回應。頁面只查核原操作，資料庫只有一筆 | 通過 | 通過 |
| RACE-01 | 兩位員工的接手請求都到達後才一起處理。一方成功，另一方顯示衝突，沒有額外寫入 | 通過 | 通過 |
| STATE-01 | 尚未接手、epoch 過舊或不是接手者時，回覆與交還顯示衝突，不登出也不寫入 | 失敗 | 通過 |
| TRANSFER-OWNED | 真人已接手的案件不能再由原 AI 通話提出轉接 | 通過 | 通過 |
| TENANT-01 | 他店登入開啟本店 Thread，並直接送出五種寫入 | 通過 | 通過 |
| REVOKE-WRITE、READ、SESSION | 據點成員撤權後寫入或讀取，以及登入撤銷後寫入，畫面不留受限資料 | 通過 | 通過 |
| SCOPE-01 | 唯讀登入沒有操作按鈕，直接送出也被拒。畫面開啟後才失去寫入權限時同樣被拒 | 通過 | 通過 |
| SHAPE-01 | 以同一組動作比對合成伺服器與正式 API 的狀態碼、標頭、欄位、租約與通話狀態 | 失敗 | 通過 |

FLOW-01 在基準只有轉接中的狀態文字不符，資料庫各步驟都已正確。SHAPE-01 的失敗是合成伺服器的差異，不是產品缺陷。

「沒有寫入」的核對方式：以管理連線計算兩個據點所有含 `tenant_id` 的資料表的筆數與內容雜湊，前後必須完全相同。

FLOW-01 各步驟的資料庫結果，三種瀏覽器相同：

| 步驟 | `owner_epoch` 與狀態 | 案件 owner（版次） | 回覆事件 | 待送紀錄 |
| --- | --- | --- | --- | --- |
| 開啟 Thread | 3 `HUMAN_QUEUED` | AI（0） | 0 | 0 |
| 接手並併入 Work | 4 `HUMAN_ACTIVE` | 登入的員工（1） | 0 | 0 |
| 回覆 | 4 `HUMAN_ACTIVE` | 登入的員工（1） | 1 | 1 |
| 轉接查核 | 不變。轉接依序為 `REQUESTED`、`RINGING`、`CONNECTED` | 登入的員工（1） | 1 | 1 |
| 交還並恢復 AI | 5 `AI_RESUME_PENDING`、6 `AI_ACTIVE` | AI（2） | 1 | 1 |

### 查出的缺陷

| 分類 | 基準的實際結果 | 修正 |
| --- | --- | --- |
| 產品缺陷 | 尚未接手、epoch 過舊或不是接手者時，回覆與交還回 403 `SCOPE_DENIED`。頁面把 403 視為撤權，清空畫面並要求重新登入 | `services/application/threads.py` 改回 409 `THREAD_CONFLICT`，符合[入口契約](../../../specs/full_v1/application/README.md)「版本或操作衝突為 409」。據點、權限與撤權仍為 403 |
| 產品缺陷 | 轉接中的語音會話顯示「未接通」，看不出為什麼不能再次轉接 | `thread-workbench.mjs` 補上 `TRANSFERRING`、`CONNECTING`、`DISCONNECTED` 的文字 |
| 合成伺服器差異 | 見下表 | `server.mjs` |

回歸另有 `test_thread_http.py`（正式 PostgreSQL，三種租約不符都是 409 且沒有寫入）與
`thread_workbench_dom.test.mjs`（狀態文字，舊碼失敗）。

任務列出的優先核對項目：

| 項目 | 結果 |
| --- | --- |
| 冪等鍵 | 頁面送出的都是小寫標準 UUID。原鍵重送為 409，沒有第二筆 |
| `application/problem+json` | 頁面能正確讀取錯誤代碼與說明 |
| `take-over` 的 `expected_lease` | 送出 Thread、attempt 與接手後的 epoch 4，伺服器接受 |
| 交還後的 epoch | `return-to-ai` 送出 epoch 5，恢復後為 6，頁面顯示相同 |

合成伺服器原本與正式 API 的差異，現在都由 SHAPE-01 核對：

| 項目 | 正式 API | 原合成回應 |
| --- | --- | --- |
| 標頭 | 錯誤為 `application/problem+json`，都有 `X-Trace-Id` | 一律 `application/json; charset=utf-8`，沒有 trace |
| 冪等鍵不是標準 UUID | 400 | 接受 |
| 轉接後的語音會話 | `TRANSFERRING`，再次轉接為 403（DEV-62 起為 409） | 仍為 `ACTIVE`，再次轉接為 200 |
| `take-over`、`return-to-ai` 的租約不符 | 403（DEV-62 起為 409） | 409 |
| `status.attempts` | 物件 | 陣列 |
| `take-over` 的 `work` | 物件 | `null` |
| `return-to-ai` 的 `reads`、`snapshot`、`merged`、`human_current` | 有內容 | 空物件 |

正式 API 也不接受真人已接手的案件由原通話提出轉接。合成案例的步驟是先接手再轉接，因此合成的語音會話改屬於同一
Thread 的另一案，並多一通可轉接的會話，案例與斷言都不必修改。

### 模擬範圍

頁面、授權範圍、租約、冪等鍵、交易與投影都走正式程式。只有下列項目是替身：

| 替身 | 做法 | 沒有因此驗證的部分 |
| --- | --- | --- |
| 登入 | `StaticSessionResolver` 的合成身分，`Authorization` 由瀏覽器 context 注入 | 真實登入、憑證更新與頁面取得憑證的方式 |
| LINE 渠道供應商 | 合成簽章的旅客訊息經正式收件入口入庫。回覆只在同一交易排入待送紀錄 | 真實收件、送達與已讀 |
| PBX | 沿用既有測試的 `connected()` 與 WebRTC 合成能力，響鈴與接通由案例指定 | 真實通話、接通與掛斷 |
| 接手證據來源 | 合成的收件匣認領紀錄 | 真實派工與認領 |

`ThreadRuntime` 另需要部署端提供組裝掛點，repo 沒有正式實作：

- `authorize` 一律允許，拒絕都來自正式的登入權限、據點成員與租約檢查。
- `evidence` 從資料庫選出目前的 Work，並附上資料準備時建立的身分連結。
- `replies` 從資料庫讀取案件版次，並附上合成的聯繫同意。
- `source_reader` 固定回傳一筆合成價格。
- 每位員工各有一份 `Application`，因為 `PostgresWorkbenchRepository` 綁定單一登入者。

### 防止漏跑

[工作流程](../../../.github/workflows/workbench-browser.yml)的 `workbench-api-browser` 與原有工作共用同一份檢查程式，
按「瀏覽器加案例編號」核對桌面 78 筆與觸控 18 筆。少一筆、多一筆、重複、略過、失敗或重試都使工作失敗。每次執行先確認
21 個反向檢查都以預期原因失敗。設定與檔名都獨立，`pytest tests` 不會收集。

- 桌面 11 個：收集數為零、沒有結果、沒有結果檔、沒有資料庫、該次結果為失敗、漏跑一種瀏覽器、每案跑兩次、
  缺一個案例、多一個案例、略過與重試後通過。
- 觸控 10 個（DEV-65）：桌面全過但沒有跑觸控、三種瀏覽器各自只漏跑觸控、每案跑兩次、缺一個案例、多一個案例、
  略過、失敗與重試後通過。

### 已知限制

- 併入 Work 的結果不明時若登出或重新載入，接手原因與查核入口不會保留。資料庫仍只會成立一次。
- 頁面以既有的同源 `fetch` 呼叫。正式部署如何帶入登入不在本卡範圍。

## 合成 API 的結論

- Chromium、Firefox、WebKit 各 19 項，修正後 57 筆全過，沒有略過、重試或重複。
- 頁面未修改時，Chromium 與 Firefox 各 19 項全過，WebKit 有 4 項失敗。原因相同：WebKit 預設焦點框太淡。
  已在頁面自訂焦點框，斷言沒有放寬。
- Firefox 沒有查出產品缺陷。三種瀏覽器的案例操作步驟完全相同，沒有任何案例因平台差異改用別的操作。

## 三種瀏覽器的執行紀錄（DEV-60）

| 項目 | 基準（產品碼未改） | 修正後 |
| --- | --- | --- |
| 完整 SHA | `f392723b231cb549ef435dcb6722c6b9f7dfb2d8` | `f20eb3cc9536dcf451357f3ab247da4140754215` |
| 執行 | [51830218569](https://github.com/ajoe734/travel-ai-platform/actions/runs/51830218569) | [51832044305](https://github.com/ajoe734/travel-ai-platform/actions/runs/51832044305) |
| Chromium 161.0.8219.4（revision 1260） | 通過 19、失敗 0 | 通過 19、失敗 0 |
| Firefox 162.0.1（revision 1589） | 通過 19、失敗 0 | 通過 19、失敗 0 |
| WebKit 27.2（revision 2413） | 通過 15、失敗 4 | 通過 19、失敗 0 |
| 合計 | 57 筆：通過 53、失敗 4、略過 0 | 57 筆：通過 57、失敗 0、略過 0 |
| `thread-workbench.html` SHA-256 | `1c62ea67ce33f30962bbd68375db57a46e046757c3971bb9d4bf615cb1a960e2` | `7a0e778bba83daa066b0fde3c766bce72742e6904832adc6afe9eda29fe0bcb2` |
| `thread-workbench.mjs` SHA-256 | `bb727c0fea14da57240b7241577567b7eb4ef1ec64203f4bfa8862bf5287a0f4` | 相同，沒有修改 |

三種瀏覽器都由 lockfile 固定的 Playwright 1.66.1 安裝，在 `ubuntu-24.04` 以 headless 執行。基準的
`clients/full_v1` 與起點 `29c31f5e` 完全相同。候選本身的執行編號列在 PR，由 `pull_request` 事件重跑同一套案例。

### 失敗原因分類

| 分類 | 案例 | 實際結果 | 處理 |
| --- | --- | --- | --- |
| 產品缺陷 | WebKit 的 KB-01、ZOOM-100、ZOOM-200、ZOOM-400 | 焦點位置都正確，焦點框也有畫出來，但顏色是 `rgb(92,156,233)`，對白底 2.84:1、對頁面底色 2.67:1。案例只計對比達 3:1 的像素，因此量到 0 | `thread-workbench.html` 加上 `:focus-visible{outline:3px solid var(--ink);outline-offset:2px}`，對白底 13.19:1、對頁面底色 12.37:1 |
| 測試寫法 | WebKit 的 SRC-01 | 測試在最後一步請求不存在的 `/README.md`，並試圖讀取這個 404 的本文。WebKit 沒有本文可讀而回報錯誤 | 只讀取成功的回應。正式檔案若載入失敗，仍會因檔名清單缺項而失敗 |
| 瀏覽器平台差異 | 無 | 沒有案例因此失敗 | 無 |

SRC-01 的測試寫法問題出現在更早的
[51826492856](https://github.com/ajoe734/travel-ai-platform/actions/runs/51826492856) 與
[51827441811](https://github.com/ajoe734/travel-ai-platform/actions/runs/51827441811)。兩次都在檢查程式的反向驗證
階段就停止，沒有跑到完整案例，不是產品結果。

焦點框是 CSS 繪製結果，DOM 替身沒有樣式引擎，無法重現，因此沒有新增 `thread_workbench_dom.test.mjs` 案例。
回歸由上列四個瀏覽器案例負責。

### 逐項查過的待查方向

| 方向 | 結果 |
| --- | --- |
| WebKit 以 Tab 移到按鈕 | Linux 版 WebKit 會停在按鈕，與另外兩種相同。macOS 與 iOS 的 Safari 有自己的鍵盤設定，沒有驗證 |
| 焦點框樣式與像素比對 | 查出上述產品缺陷。拿掉焦點樣式後量到 0 個變動像素的反向驗證，修正後在三種瀏覽器都成立 |
| `select` 寬度估算 | WebKit 的箭頭區約 23 px，大於原本估的 16 px。改以 32 px 計，並在量不到實際字型時判為失敗。這是收緊，修正後三種瀏覽器仍通過 |
| `overflow-wrap` | 三種瀏覽器在 320、390、1280 px 都沒有水平捲動或裁切 |
| `deviceScaleFactor` | 1、2、4 倍在三種瀏覽器都符合設定值 |
| 回應中斷 | 三種瀏覽器都進入「結果尚未確認」，只能查核，沒有重送 |

## Chromium 的歷史紀錄（DEV-52）

本節與下方「案例」、「缺陷與修正」的基準和修正後欄位，是 DEV-52 當時只用 Chromium 的結果，保留原數字。

- 未修改的頁面 19 項中 15 項失敗，修正後 19 項全過，沒有略過或重試。
- 任務列出的三項假設：長識別碼溢出成立，重繪時焦點遺失成立，焦點樣式看不見在 Chromium **不成立**，
  當時因此沒有另加焦點樣式。DEV-60 查出 WebKit 的預設焦點框對比不足，才加上自訂樣式。
- 另外查到五個問題，一併修正，見「缺陷與修正」。

| 項目 | 基準（產品碼未改） | 修正後 |
| --- | --- | --- |
| 完整 SHA | `712d1f7716f7a32c5b00a2e8345ce9b54289c1e8` | `48660d4331618f889ff168f92eaf3733ce3f03d6` |
| 執行 | [51675797478](https://github.com/ajoe734/travel-ai-platform/actions/runs/51675797478) | [51677486077](https://github.com/ajoe734/travel-ai-platform/actions/runs/51677486077) |
| 案例 | 19 項：通過 4、失敗 15、略過 0 | 19 項：通過 19、失敗 0、略過 0 |
| `thread-workbench.html` SHA-256 | `10ac01c1dc36dc5207d2ecf95947eba36bb815e7091da01e35686944f611c72d` | `1c62ea67ce33f30962bbd68375db57a46e046757c3971bb9d4bf615cb1a960e2` |
| `thread-workbench.mjs` SHA-256 | `78743f2cd9484ff0b5fe33729d6f976ec88190a966a2a869e6fa185b82635524` | `bb727c0fea14da57240b7241577567b7eb4ef1ec64203f4bfa8862bf5287a0f4` |

兩次都使用 Playwright 1.66.1 與 Chromium 161.0.8219.4（revision 1260，`ubuntu-24.04`，完整瀏覽器的
headless 模式）。各執行的 artifact 含 `results.json` 與各寬度截圖，保存 90 天。

表中的修正後 SHA 是 DEV-52 最後一次變更受測檔案的提交。更早的
[51675509657](https://github.com/ajoe734/travel-ai-platform/actions/runs/51675509657) 在進入案例前就因
SRC-01 的測試寫法錯誤停止，不是產品結果。

與原卡基準比對：`git diff 867d35bb051211f51088048266e9557c6a30ea83 48660d4331618f889ff168f92eaf3733ce3f03d6 -- clients/full_v1`

- `application.mjs`、`forms.mjs`、`interaction.mjs` 相同。
- `thread-workbench.html` 與 `thread-workbench.mjs` **不同**，差異就是 DEV-52 的修正。
- `867d35bb` 與 DEV-52 起點 `d3c80871` 的 `clients/full_v1` 完全相同，所以基準結果適用於 `867d35bb`。

原卡若要沿用修正後的結果，受測候選必須含 DEV-52 與 DEV-60 的修正。只含 `867d35bb` 的候選適用的是上表基準那一欄。

## 案例

| 編號 | 內容 | 基準 | 修正後 |
| --- | --- | --- | --- |
| SRC-01 | 瀏覽器收到的頁面與模組逐檔雜湊等於 repo 檔案。伺服器只監聽 `127.0.0.1` | 通過 | 通過 |
| KB-01 | 只用鍵盤完成登入、開啟、接手、回覆、轉接查核、交還、返回，逐步核對焦點與焦點樣式 | 失敗 | 通過 |
| FOCUS-01 | 讀取中輸入文字，重繪後焦點與未送出的文字都保留 | 失敗 | 通過 |
| FOCUS-02 | 讀取中重複按重新整理 | 失敗 | 通過 |
| FOCUS-03 | 看過引用、收據、錄音三個子頁後逐層返回 | 失敗 | 通過 |
| RWD-320、390、1280 | 各寬度下十個畫面沒有水平捲動、裁切或遮擋，含 200 字元 business_key 與 160 字元外部編號 | 失敗 | 通過 |
| ZOOM-100、200、400 | 等效縮放下檢閱並完成接手確認 | 失敗 | 通過 |
| AUDIO-01 | 八種不可播放狀態在 Session 與錄音頁都有可見原因 | 通過 | 通過 |
| AUDIO-02 | 逐字稿自己的錄音狀態也有可見原因 | 失敗 | 通過 |
| AUDIO-03 | 不需音訊完成轉接查核與回覆，頁面沒有使用任何音訊介面 | 通過 | 通過 |
| NEG-01 | 回覆結果不明，查到原事件後不重送 | 失敗（只有焦點） | 通過 |
| NEG-02 | 轉接結果不明，反覆查核不重送，且沒有其他可寫操作（DEV-63 起改為以原鍵查到狀態） | 失敗（只有焦點） | 通過 |
| NEG-03 | 寫入或讀取時撤權，畫面、欄位與瀏覽器儲存都不留受限資料 | 失敗（只有焦點） | 通過 |
| NEG-04 | 讀取失敗可重試，已完成的寫入不重送 | 失敗（只有焦點） | 通過 |
| NEG-05 | 送出中連按只送出一次 | 通過 | 通過 |

NEG-01 至 NEG-04 在基準的失敗全部是焦點掉到 `body`。不重複寫入與撤權清空資料在基準就已成立。

縮放以 1280×1024 為 100%，用 640×512（DPR 2）與 320×256（DPR 4）的 CSS viewport 驗證 200% 與 400%。
**這是等效重排，不是瀏覽器的縮放功能，也不是實機。**

## 缺陷與修正

| 缺陷 | 基準的實際結果 | 修正位置 |
| --- | --- | --- |
| 長識別碼撐寬頁面 | 320 px 畫面可捲動寬度 1954 px，1280 px 畫面為 2224 px | `thread-workbench.html` 的 `overflow-wrap:anywhere` |
| 重繪後焦點掉到 `body` | 登入、接手、回覆、轉接、查核、交還、撤權、讀取失敗之後全部發生 | `focusAfterRender()` |
| 讀取中輸入的文字在重繪後消失 | 回覆欄變成空白 | `render()` 保留同一 Thread 未送出的輸入，`accepted()` 清掉伺服器已接受的內容 |
| 讀取中再按重新整理，畫面換成只有「讀取中…」 | 全部操作與焦點消失 | `guarded()` 等較晚的讀取完成才重繪 |
| 返回首頁後焦點位置不對 | 接手或交還後返回，會回到隱藏的 work 路由，焦點在 `body`。看過子頁後返回，焦點在標題而不是開啟按鈕 | `continueWork()` 改用 `ui.back()`，`returnTrigger` 取代只記最後一次的焦點三元組 |
| 窄螢幕的回覆對象下拉選單顯示不全，畫面也沒有完整編號 | 320、390 與 640 px 都看不到完整訊息編號與時間 | `renderEvent()` 在事件列顯示編號與時間 |
| 逐字稿自己的錄音不可播放原因沒有顯示 | 八種狀態都沒有文字 | `renderEvent()` 顯示事件的 `audio` |
| 交還續辦送出中再按一次交還，結果不明後永久停在查核畫面 | `thread_workbench_dom.test.mjs` 新增案例在舊碼失敗 | `handle()` 忽略目前狀態不允許的寫入 |

最後一項由 DOM 替身測試重現，不是瀏覽器案例。

## 防止漏跑

[工作流程](../../../.github/workflows/workbench-browser.yml)以單一工作 `workbench-browser` 依序安裝並執行三種瀏覽器，
整個工作約 2 分鐘，因此沒有拆成 matrix。所有結果在同一個 artifact，以瀏覽器名稱區分。

檢查程式列出 3 種瀏覽器與 21 個案例，按「瀏覽器加案例編號」逐筆核對 63 筆。少一筆、多一筆、重複、略過、失敗或
重試都使工作失敗。SRC-01 另核對實際啟動的瀏覽器與掛名相同。案例不重試，也不允許 `test.only`。

每次執行會先確認下列 18 個反向檢查都失敗，而且失敗原因符合預期：

| 情況 | 做法 |
| --- | --- |
| 收集數為零、因此沒有任何結果、沒有結果檔 | 實際執行，3 個檢查 |
| 找不到某個瀏覽器、該筆結果為失敗、只漏跑該瀏覽器 | 三種瀏覽器各實際執行一次，9 個檢查 |
| 每個案例跑兩次 | 以 `--repeat-each=2` 實際執行 |
| 缺一個案例、多一個案例、多一種瀏覽器 | 以實際結果搭配不同的必要清單，3 個檢查 |
| 只有 Firefox 略過、只有 Firefox 重試後才通過 | 改寫實際結果檔中 Firefox 那一筆，2 個檢查 |

焦點樣式除了核對計算樣式，還比較有無樣式時的畫面像素，並以拿掉樣式後量到 0 個變動像素作反向驗證。

三套 Node 測試（DEV-63 為 164 項，DEV-66 為 168 項通過、0 失敗、0 略過）由
[test_client.py](../../../tests/full_v1_interaction/test_client.py) 的 `test_node_suite` 執行，任一失敗、略過或
沒有收集到案例都使 pytest 失敗。同檔的 `test_browser_fixture_matches_projection` 以正式的
`project_workbench_timeline()` 逐層核對合成 timeline 的欄位。

| Node 測試 | 基準 | 修正後 |
| --- | --- | --- |
| `interaction` | 通過 48、失敗 0、略過 0 | 通過 48、失敗 0、略過 0 |
| `thread_timeline` | 通過 29、失敗 0、略過 0 | 通過 29、失敗 0、略過 0 |
| `thread_workbench_dom` | 通過 65、失敗 0、略過 0 | 通過 66、失敗 0、略過 0（新增一項） |

## 重跑

在 GitHub 執行，開發與 Supervisor VM 不啟動瀏覽器或測試伺服器。推送或 PR 變更
`clients/full_v1`、`tests/full_v1_browser`、`services`、`db`、`connectors`、沿用的測試資料或工作流程檔時自動觸發。

## 限制

- 只有 Playwright 在 Linux 上的 Chromium、Firefox 與 WebKit。沒有測 Safari、iPhone、Android、螢幕閱讀器、
  螢幕鍵盤或實體手機。觸控只有自動化介面送出的模擬。字型、表單元件外觀與鍵盤設定可能與 macOS、iOS 及 Windows 不同。
- `workbench-browser` 的 `/v1` 是合成回應，欄位由 `test_browser_fixture_matches_projection` 與 SHAPE-01 比對。
  授權與交易由 `workbench-api-browser` 驗證，真實渠道與電信線路都沒有驗證。
- 關閉的下拉選單在窄螢幕仍只顯示一行，完整編號與時間要看同一畫面的事件或 Session 列。
- 事件正文、逐字稿文字與可播放錄音仍沒有讀取端點，這是既有缺口。

## 接回原卡

作為 `VOICE-E2E-TRAVEL-01` 的 `design_and_devices` 與 `release_matrix` 的**開發證據**，不關閉任何一項。
實體手機、Google 設計成果與審查、059 逐帳號證據仍由原卡保留。
