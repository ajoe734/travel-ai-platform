# FV1-UI-THREAD-CONTENT-DEV 解阻診斷紀錄

Task-ID: `FV1-UI-THREAD-CONTENT-DEV-UNBLOCK-MANUAL-UNBLOCK`
Helper parent: `FV1-UI-THREAD-CONTENT-DEV`（owner `Antigravity`，reviewer `Codex`）
本 helper owner: `Codex2`；reviewer: `Antigravity2`

## 結論

本輪唯讀快照於 `2026-12-27`、`git fetch origin` 後取得，`origin/dev` 為
`32a9357c670dee577fb4a366e71c9bc1d43f3dd7`。父卡不是因受管內容定位或逐字稿／
錄音授權實作未完成而卡住。PR [#551](https://github.com/ajoe734/travel-ai-platform/pull/551)
的 **PR head SHA** 是 `19dcb3251a691176b591fdefeeae4925f188c442`；Repository
validation run `52006339220` 是 **PR 合併結果**，實際檢出 SHA 為
`fa5f48ce8ca3b6688c8cc2990280bb4faf643579`，不是直接檢出 PR head。該 run 的
`validate`、`db-migration-lifecycle`、`db-repository-tests` 均為 `SUCCESS`；後者以
PG16 app_role 實跑 `tests/db/full_v1_acceptance/test_transcript_audio_access.py` 7/7
通過。

唯一阻塞為範圍外的 Workbench API browser teardown。Workbench browser run
`52006339215` 也是 **PR 合併結果**（實際檢出同為
`fa5f48ce8ca3b6688c8cc2990280bb4faf643579`；PR head 仍為
`19dcb3251a691176b591fdefeeae4925f188c442`）。其 `workbench-api-browser` 失敗，
其餘 101 個案例通過。失敗路徑是 `TOUCH-PHONE` 停機：

1. `services/application/__main__.py` 的
   `PhoneAcceptanceHarness._control()` 在回傳 200 內容被 WSGI 寫出前，即以
   daemon thread 呼叫 shutdown；
2. `scripts/run_full_v1.py` 的 `_stop_phone_acceptance()` 只捕捉 `OSError`，
   未將 `http.client.IncompleteRead` 視為「請求已送出、不可重送，仍須查核原
   PID 與埠」的狀態；
3. API browser 的 `pauseStop` 因此收到截斷回應，隨後狀態檔被提早刪除，導致
   firefox/webkit 找不到隔離測試狀態檔。

既有草稿 commit
`e6cbdfcc2d85266a05184d0b4c210f814c008e1e`（基準
`32a9357c670dee577fb4a366e71c9bc1d43f3dd7`）已覆蓋該單元；其後的
`e8aa8ec311eba89760831858d02e73a00c17b396` 為帶 `-x` 的等價 cherry-pick。
`git diff --exit-code e6cbdfcc e8aa8ec3 --` 四個限定檔案退出 `0`。兩者均非
`origin/dev` 的祖先（各 exit `1`），故不能把草稿當作已接回／已驗收的修正。

## 實際解阻依賴與父卡具體接續步驟

實際解阻依賴是無前置依賴、`in_progress` 的 P0
`FIX-PHONE-SHUTDOWN-RACE-20261227`（owner `Antigravity`，reviewer `Claude`），其
`write_scopes` 正是這四檔：`services/application/__main__.py`、
`scripts/run_full_v1.py`、`tests/full_v1/application/test_phone_acceptance_cli.py`、
`tests/full_v1/application/test_phone_acceptance_wsgi.py`。

不可把 `FV1-APP-SINGLE-ENTRY` 誤列為父卡的等待對象。該卡目前是 `backlog`，且
`depends_on=[VOICE-E2E-TRAVEL-01-DEV-71]`；DEV-71 的 PR #544 又受同一 PHONE 停機
競態阻塞。若等待 APP-SINGLE-ENTRY，會構成互等死鎖。FIX 卡是為切開這個死鎖而建立的
最小獨立單元；APP-SINGLE-ENTRY 後續仍可接回其餘既有範圍，但不是本解阻的 gate。

本 helper 與父卡不得複製 PHONE 產品碼。FIX 卡 owner 必須從最新 `origin/dev` 以
`git cherry-pick -x e6cbdfcc2d85266a05184d0b4c210f814c008e1e` 或等效保留原作者方式
接回，重跑五個正反例（WSGI 回應寫完／連線中斷後停機、截斷回應仍查核 PID 與埠、未
釋放時不可清資料庫或刪狀態檔），再以同一候選完成異家獨審與必要完整 CI，合併至
`origin/dev`。本 VM 依限制不啟動產品 server、browser 或 PostgreSQL；這些產品驗收
由 FIX 卡候選的 hosted workflow 收證。

父卡在 FIX 合併前維持 `blocked`。FIX 候選合併至 `origin/dev` 後，父卡 owner 應：

1. 在 PR #551 分支 `antigravity/fv1-ui-thread-content-dev` 正常併入最新
   `origin/dev`，產生新的 candidate SHA；已發布分支使用 `git merge origin/dev`，
   不 rebase、amend 或 force-push。
2. 只取得 FIX 已在 `dev` 的修補；不得把 PHONE 程式碼複製到 PR #551 相對 `dev` 的
   diff，也不得以改動 #551 原候選來假造重驗。
3. 對新 candidate 重新 handoff，交由異家獨立 reviewer 審查，並完成新 candidate 的
   完整 CI；PR workflow 的 `pull_request` 僅在預設 `opened`／`synchronize`／
   `reopened` 事件觸發，不能靠 `labeled` 觸發。
4. 以新 PR 合併結果的 `workbench-api-browser` 與三項 Repository validation 都
   `COMPLETED`／`SUCCESS` 為準，才可繼續整合。**不得只 rerun 舊 run
   `52006339215`**：那只重測不含 FIX 的舊 PR 合併結果
   `fa5f48ce8ca3b6688c8cc2990280bb4faf643579`。

依 dispatched-worker 單卡寫入保護，本 helper 不直接改寫 owner 為 `Antigravity` 的
父卡 machine truth；本文件與本卡 handoff 提供可由合併流程帶回的具體 `next`。

> **整合處置警示**：本卡沒有 `resolved_parent_status`。`ai_status.py` 的
> `transition_after_merge`（753–775）會呼叫 `apply_unblock_parent_resolution`，而
> `unblock_parent_resolution_fields`（1260–1296）未收到 `PARENT_STATUS` 時預設
> `todo`。本文件本身不會改 machine truth；在 FIX 尚未合併、父卡仍等待 FIX 時，
> 執行本 helper 合併轉換的流程**必須顯式帶入** `PARENT_STATUS=blocked`、
> `PARENT_WAITING_FOR=Antigravity` 與 `PARENT_NEXT`（指定等待
> `FIX-PHONE-SHUTDOWN-RACE-20261227` 合併後依本節四步重建 PR #551 candidate）。
> 否則父卡會被提前改為 `todo`。

## 驗收與證據對照

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| F1：誤列 APP-SINGLE-ENTRY 為解阻依賴，漏掉死鎖 | 本檔「實際解阻依賴與父卡具體接續步驟」；`ai-status.sh show` 的 FIX、APP-SINGLE-ENTRY、DEV-71 | 舊文等待 APP-SINGLE-ENTRY，該卡又等 DEV-71，後者受同一競態阻塞 → 改列無前置的 FIX 卡為唯一 gate，保留死鎖脈絡 | `AI_NAME=Codex2 .../ai-status.sh show` 四張卡，本輪均 exit `0`；快照見本檔首節 | 不跨卡改 parent machine truth；FIX 的產品驗收與合併仍待其 owner／reviewer |
| F2：#551 重驗路徑自相矛盾 | 本檔父卡接續第 1–4 步；`.github/workflows/workbench-browser.yml:8-29` | 舊文要求重跑舊 job 又禁止變更 #551 → 改為 FIX 合併後 merge `origin/dev` 產生新 candidate、重新 handoff／獨審／完整 CI；禁止 rerun 舊 run | `nl -ba .github/workflows/workbench-browser.yml | sed -n '1,100p'`，exit `0`；`pull_request` 未宣告 `types`，採預設 opened/synchronize/reopened | 新 candidate 的 hosted browser／PG CI 未執行，待 FIX 合併後由父卡收證 |
| F3：PR CI 證據缺 PR 合併結果與實際檢出 SHA | 本檔「結論」及父卡 machine-truth 的 run 記錄 | 舊文只列 run／head → 已並列 #551 head `19dcb...`、兩個 PR 合併結果的實際檢出 `fa5f...`，並標明非直接檢出 head | `AI_NAME=Codex2 .../ai-status.sh show FV1-UI-THREAD-CONTENT-DEV`，exit `0`；run `52006339220`／`52006339215` 的來源、head 與 checkout SHA 見該卡歷史 handoff／progress | 未向 GitHub 重抓 hosted log；沿用 parent machine-truth 已保存 metadata，不將舊綠燈視為新 candidate 證據 |
| F4：§0.7 表格、未執行佔位語句與 task-scoped 證據不足 | 本表 F1–F5 與下節「本輪實測檢查」 | 舊文含「待執行／應僅／應帶」佔位語句 → 改為實測命令、退出碼與結果 | 下節列出 diff、repository validation、secret hygiene、patch 等價／祖先、狀態查詢與 scope 結果 | 產品 server、PostgreSQL、browser、Docker、真實電話／供應商均未執行，原因為純文件範圍與 VM 限制 |
| F5：helper 合併會預設提前解除父卡 | 本檔整合處置警示；`tools/development-orchestrator/bin/ai_status.py:753-775,1260-1296` | 舊文未警示 → 已要求合併流程顯式傳 `PARENT_STATUS=blocked`、`PARENT_WAITING_FOR=Antigravity`、`PARENT_NEXT` | `nl -ba tools/development-orchestrator/bin/ai_status.py | sed -n '740,790p;1250,1310p'`，exit `0`；參照 `support/unblock/CI-FAST-THEN-FULL-20261227/CI-FAST-THEN-FULL-20261227-UNBLOCK-MANUAL-UNBLOCK.md:114` | 未執行 merge transition；僅記錄正確整合參數，實際寫入由合併流程負責 |
| Acceptance：只作 task-scoped canonical 變更並交付 commit/push/PR 證據 | 僅本檔；不改 PHONE 程式碼、父卡或機器狀態 | 不適用（純文件修復） | 提交後以 `git diff --name-only origin/dev...HEAD`、`git diff --cached --check`、`git push`、遠端 SHA 與 PR head 核對；完整 candidate 資訊列入 handoff | 本卡新 candidate hosted checks／review 均待 handoff 後的 lifecycle，不能冒稱通過 |

## 本輪實測檢查

- `git fetch origin`：exit `0`；快照 `origin/dev=32a9357c670dee577fb4a366e71c9bc1d43f3dd7`。
- 四張 task slice 的 `AI_NAME=Codex2 .../ai-status.sh show`：均 exit `0`；F1、F3 的
  machine-truth 來源見本表。
- `git diff --exit-code e6cbdfcc... e8aa8ec3... -- <four files>`：exit `0`；兩個
  `git merge-base --is-ancestor <sha> origin/dev`：各 exit `1`，確認 F1 的既有草稿
  尚未合併。
- 本文件完成編輯後：`git diff --check` exit `0`；
  `python3 scripts/validate_repository.py` exit `0`（12 original files、1612 links、5 JS
  scripts）；`python3 scripts/check_secret_hygiene.py` exit `0`；
  `git diff --name-only origin/dev...HEAD` 與 working-tree `git diff --name-only` 都只列本檔。
- 未執行且不宣稱通過：產品 pytest、PostgreSQL、Workbench browser、產品 server、
  Docker、真實電話或外部供應商；本 helper 沒有產品碼變更，且 VM 禁止啟動相關環境。
