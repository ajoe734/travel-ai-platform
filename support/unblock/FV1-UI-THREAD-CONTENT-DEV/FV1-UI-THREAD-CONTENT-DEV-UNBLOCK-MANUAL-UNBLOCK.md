# FV1-UI-THREAD-CONTENT-DEV 解阻診斷紀錄

Task-ID: `FV1-UI-THREAD-CONTENT-DEV-UNBLOCK-MANUAL-UNBLOCK`
Helper parent: `FV1-UI-THREAD-CONTENT-DEV`（owner `Antigravity`，reviewer `Codex`）
本 helper owner: `Codex2`；reviewer: `Antigravity2`

## 結論

父卡不是因受管內容定位或逐字稿／錄音授權實作未完成而卡住。PR
[#551](https://github.com/ajoe734/travel-ai-platform/pull/551) 的候選
`19dcb3251a691176b591fdefeeae4925f188c442` 已獲同版獨審，且 Repository
validation 的 `validate`、`db-migration-lifecycle`、`db-repository-tests` 均為
`SUCCESS`；後者以 PG16 app_role 實跑
`tests/db/full_v1_acceptance/test_transcript_audio_access.py` 7/7 通過。

唯一阻塞為範圍外的 Workbench API browser teardown。`workbench-api-browser`
於 run `52006339215` 失敗；其餘 101 個案例通過。失敗路徑是
`TOUCH-PHONE` 停機：

1. `services/application/__main__.py` 的
   `PhoneAcceptanceHarness._control()` 在回傳 200 內容被 WSGI 寫出前，即以
   daemon thread 呼叫 shutdown；
2. `scripts/run_full_v1.py` 的 `_stop_phone_acceptance()` 只捕捉 `OSError`，
   未將 `http.client.IncompleteRead` 視為「請求已送出、不可重送，仍須查核原
   PID 與埠」的狀態；
3. API browser 的 `pauseStop` 因此收到截斷回應，隨後狀態檔被提早刪除，導致
   firefox/webkit 找不到隔離測試狀態檔。

這是另一張卡 `FV1-APP-SINGLE-ENTRY` 的既有、明確限定修補單元；不得在本
helper 或父卡複製其產品碼。既有草稿 commit
`e6cbdfcc2d85266a05184d0b4c210f814c008e1e`（基準
`32a9357c670dee577fb4a366e71c9bc1d43f3dd7`）已覆蓋該單元；其後的
`e8aa8ec311eba89760831858d02e73a00c17b396` 為帶 `-x` 的等價 cherry-pick。
`git diff --exit-code e6cbdfcc e8aa8ec3 --` 四個限定檔案退出 `0`。目前兩者都
不是 `origin/dev` 的祖先，且 `FV1-APP-SINGLE-ENTRY` 仍是 `backlog`，故不能
把草稿當作已接回／已驗收的修正。

## 父卡具體接續步驟

父卡應維持 `blocked`，等待 **FV1-APP-SINGLE-ENTRY** 按其既有 `next` 接回
此單一修補：

1. 原 owner 以最新 `origin/dev` 核對 `e6cbdfcc`，以 `git cherry-pick -x` 或
   等效方式保留原作者，且只觸及下列四檔：
   `services/application/__main__.py`、`scripts/run_full_v1.py`、
   `tests/full_v1/application/test_phone_acceptance_cli.py`、
   `tests/full_v1/application/test_phone_acceptance_wsgi.py`。
2. 重新執行五個正反例（WSGI 回應寫完／連線中斷後才停機；截斷回應仍查核 PID
   與埠；埠未釋放不可清庫或刪狀態檔），再跑該卡已列的非服務 application／
   integration 回歸。此 VM 不啟動產品 server、browser 或 PostgreSQL；這些項目
   交由同一候選的 hosted workflow。
3. 原 owner 普通推送、建立 PR，交給未參與修補的異家 reviewer，同一 SHA 完成
   必要 hosted CI 並合併 `dev`。
4. 父卡 owner 隨後以合併後基線，對 PR #551 的原候選重新執行／等待
   `workbench-api-browser`；只有該 job 與既有三項 Repository validation 都是
   `SUCCESS`，才可由 GitHub bus 解除候選失敗並繼續整合。不得重送對話內容操作或
   為了重跑而修改 #551 候選。

父卡 `next` 已明載相同的接回位置（含 `e6cbdfcc`、限定四檔及「先由
Supervisor 接回同一修補」）。依 dispatched-worker 單卡寫入保護，本 helper
不直接改寫 owner 為 `Antigravity` 的父卡 machine truth；本文件和本卡 handoff
提供可由完成流程帶回的具體 next。

## 驗收與證據對照

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| 診斷為何 dependency-ready 父卡仍 blocked | PR #551、`PhoneAcceptanceHarness._control`、`_stop_phone_acceptance` | #551 的 PG16 授權測試 7/7 通過；範圍外 teardown 因 `IncompleteRead` 使 API browser 失敗 | `ai-status.sh show FV1-UI-THREAD-CONTENT-DEV`；`gh pr view 551 --json statusCheckRollup`；run `52006339220` 三 job `SUCCESS`、run `52006339215` 的 `workbench-api-browser` `FAILURE` | 本機依 VM 規則未啟動 phone server／browser／PG；CI 日誌保留為 hosted 證據 |
| 僅作 task-scoped 解阻變更 | 本檔；不改父卡產品範圍或任何 PHONE 程式碼 | 不適用；記錄既有跨卡修補及接回邊界 | `git diff --name-only origin/dev...HEAD`（交審前應僅本檔）、`git diff --check` | 尚未接回的產品修補不宣稱已通過 CI 或合併 |
| 確認既有修補非重複實作 | `e6cbdfcc`、`e8aa8ec3` 的四檔差異 | `git diff --exit-code` 表示兩者補丁相同；兩 SHA 均非 `origin/dev` 祖先 | `git show --stat`、`git diff --exit-code e6cbdfcc e8aa8ec3 -- <four files>`（exit 0）；兩次 `git merge-base --is-ancestor <sha> origin/dev` 均 exit 1 | `FV1-APP-SINGLE-ENTRY` 尚 backlog，需由其原 owner 以新候選驗證、交審與合併 |
| 更新父卡的可執行下一步 | 本檔「父卡具體接續步驟」及父卡既有 `next` | 父卡先前僅等待 `Claude`；現在可定位為單一四檔 PHONE 修補接回與同 SHA CI 路徑 | `ai-status.sh show FV1-UI-THREAD-CONTENT-DEV`（本輪唯讀核對）；本 helper `handoff` 應帶相同摘要 | dispatched-worker guard 不允許 helper 直接寫入別的 owner 的 parent；父卡維持 blocked 直到依賴修補合併並使 #551 hosted API browser 通過 |

## 本輪檢查範圍

- 已完成：任務／候選狀態查詢、PR #551 check rollup 查詢、四檔草稿 patch
  等價性與 `origin/dev` 祖先關係查核。
- 本文件編輯後待執行：`git diff --check`、
  `python3 scripts/validate_repository.py`、
  `python3 scripts/check_secret_hygiene.py`。
- 未執行且不宣稱通過：PostgreSQL、Workbench browser、產品 server、Docker、真實
  電話或外部供應商。它們不屬於本純文件 helper 的 VM 可執行範圍。
