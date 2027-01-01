# Full-CI Gate & Post-Approval Trigger (`CI-FULL-GATE-DISPATCHER-20261227`)

本文件說明 `tools/development-orchestrator/github_bus.py` 的完整檢查（full-CI）明確清單閘門、核准後單次觸發機制、觸發方式比較、現行流程相容性與 §0.7 驗證證據表。

## 1. 明確完整檢查清單（Manifest）

預設值定義於 `github_bus.DEFAULT_FULL_CI_GATE`（範例設定見 `tools/development-orchestrator/config/config.example.json` 的 `github_bus.full_ci_gate`）：

| Workflow 名稱 | 流程檔路徑 | 允許事件 | 必要 Jobs | 條件 |
| --- | --- | --- | --- | --- |
| `Repository validation` | `.github/workflows/repository-validation.yml` | `pull_request` | `validate`, `db-migration-lifecycle`, `db-repository-tests` | 必跑 |
| `Workbench browser` | `.github/workflows/workbench-browser.yml` | `pull_request` | `workbench-browser`, `workbench-api-browser` | 依既有 `paths`（含 `filename` 與 `previous_filename`）判定 |

### 瀏覽器依賴與自訂設定

[Workbench browser](../../../.github/workflows/workbench-browser.yml) 的 push 和 PR 共用同一份 `&paths`，
順序與 [github_bus.py](../github_bus.py) 的 `DEFAULT_WORKBENCH_BROWSER_PATHS` 一致。
PR 更新仍先跑快速檢查，核准後才由派工器對該 head 加一次 `ci-full`。若命中路徑，
兩項瀏覽器工作和三項 Repository validation 工作都必須在同一候選成功。純派工工具變更只需後三項。

- [API fixture](../../../tests/full_v1_browser/api_server.py) 會跨領域匯入測試資料，包含函式內的延遲匯入。
  `tests/db/**` 和 `tests/full_v1/**` 取代七個逐檔條目，也涵蓋後續新增的輔助模組。
  另納入間接引用的兩個腳本，以及驗證器載入的領域、語音與工作台契約。詳見 §7。
- `workbench-api-browser` 在 `tests/full_v1_browser` 目錄以 `db/requirements.txt` 安裝依賴，
  用 [environment.lock](../../../docs/architecture/oss-inventory/environment.lock) 約束版本。
  同一個 venv 內的 `pip check` 成功後才寫入 `PYTHON`。單改鎖檔也須跑兩項瀏覽器工作。
- [範例設定](../config/config.example.json) 省略 `github_bus.full_ci_gate.workflows`。
  `full_ci_gate_settings` 沿用既有規則，未設定或空清單使用預設值，非空陣列整份取代預設值。
  換版時如有自訂清單，須核對實際載入的路徑、事件和必要工作。更新範例不會覆寫現役設定。

### Fail-closed 判定規則（`evaluate_full_ci_gate`）

自動合併（`request_candidate_auto_merge`）與已核准 `integrating` 狀態收斂（`reconcile_candidate_lifecycle`）必須同時滿足：

1. PR 狀態為 `OPEN`、無合併衝突（`mergeStateStatus != DIRTY`）、`headRefOid == candidate_sha`，且 PR 目標分支 `baseRefName` 須等於設定的 `default_branch(config)`（例如 `dev`；若 `full_ci_gate` 停用，`request_candidate_auto_merge` 仍獨立核對 `baseRefName`）。
2. `workflowRuns` 與 `pulls/{N}/files` 查詢皆成功且格式合法（任何查詢失敗一律視為 `lookup_failed`，禁止合併）。`candidate_pr_observation` 一併取得權威 `changedFiles` 整數總數；`fetch_pr_changed_files` 逐列驗證 `filename`（及非 `None` 的 `previous_filename`）為非空白字串，並核對原始檔案列數等於權威總數（rename 算一列）。缺頁、截斷、空白／無效列或缺少權威總數的空清單一律失敗（`pr_files_lookup_failed`／`pr_files_lookup_invalid`），不得豁免 `Workbench browser`；僅當權威 `changedFiles=0` 且無列時才認定有效零變更。
3. 針對 `Workbench browser`，逐筆核對 PR 變更檔案（含 rename 的 `previous_filename`）是否命中生效的 `paths`。未命中時明確寫入紀錄 `required: false, reason: "no_matching_paths", checked_files_count: <N>`，不可只因工作沒出現就放行。
4. 每個必要 workflow 都取符合條件的最新一筆完整執行，依 `created_at`、`run_id` 排序。核對 `head_sha == candidate_sha`、來源分支、允許事件，以及 `pull_requests` 內的 PR 編號和 `base.ref == default_branch(config)`。最新執行須為 `COMPLETED` 且結論為 `SUCCESS`，不得越過執行中的新一輪取舊綠燈。
   - `_workflow_matches_spec` 核對清單中的工作流路徑及名稱。上表兩個工作流的 REST `name` 可以是靜態名稱，或是 `pull_request` 的 `pr-full <head_sha>`、`pr-fast <head_sha>`、`pr-label-only <head_sha>`。路徑、事件、版本或名稱不符均不可作證。
   - `_non_full_run` 將快速檢查和無關標籤分別計入整體狀態，兩者都不能取代完整執行。只有路徑與靜態名稱都吻合時，才從 `display_title` 讀取類別。非必要的 `cancel-stale-full` 略過不影響必要工作判定。
5. 每個必要 job 須對應到該最新 `run_id`（不可沿用舊 run），且狀態為 `COMPLETED`、結論為 `SUCCESS`。`SKIPPED`、`NEUTRAL`、`CANCELLED`、`FAILURE`、缺漏或進行中一律擋下合併。
6. `latest_workflow_checks` 只在同一版本與工作流情境內排除已被取代的舊執行。整體檢查仍有失敗、尚在執行或缺乏來源證據時，`evaluate_full_ci_gate` 回傳 `satisfied: false`，不得寫成成功或自動合併。

### 已核准後遇到取消（DEV-FIX-9ED733FCA047F00E）

`sync_github_bus` 透過 `reconcile_candidate_lifecycle` 記錄必要工作流的取消，即使當次整體結果已是 `failure` 也會保留證據。下次輪詢依同一入口重算。

- 只有原交審的負責人、審查者、分支、版本與世代仍相符，且 `ci_sha`、`reviewed_sha` 都等於候選 SHA，才會重查。先前紀錄須有必要執行取消且無真正失敗，或是同版觸發已達 `unobserved_timeout` 且所有必要工作流均未觀測到。
- 同一 PR 的部分重跑、缺項或查詢失敗維持 `in_progress / failure` 並保留原快照。已見的取消不能被更早的成功取代。必要工作流出現真正失敗便停止恢復，交回負責人處理。關閉或衝突由 `reconcile-candidate` 撤銷交審。
- 只有完整閘門啟用且最新必要執行、工作和整體檢查均成功，才經 `reconcile-candidate` 恢復 `integrating / success`。合併請求仍需獨立核准及既有合併檢查。原卡 `CI-FAST-THEN-FULL-20261227` 若已撤銷交審，須待正式換版後依原流程解除阻塞、重新交審。

### 完整 CI 失敗後已推送續修提交（DEV-FIX-92ACCFF336A5EDB2）

已審候選 A 的完整 CI 失敗後，負責人可能先推送提交 B，才發現範圍不足而登錄阻塞。Supervisor 以管理交易執行
`resume-blocked` 時，`confirmed_candidate_failure` 仍以 A 自己的完整 CI 為準。PR head 等於 A 時，判定與原本相同。
head 不同時，須依序通過下列檢查，任一項不符或查不到就拒絕，看板與活動紀錄不變。

1. **來源**　PR 仍為 `OPEN`、非草稿、非跨庫、未合併，網址、來源分支與目標分支都與原候選相符。
2. **直系後繼**　compare `A...B` 的每一頁都是 `ahead`、`behind_by=0`，`base_commit` 與 `merge_base_commit` 皆為 A。
   提交筆數等於 `total_commits`，最後一筆是 B，且從 B 沿第一父提交可走回 A。
3. **提交歸屬**　第一父鏈上的每筆提交只能有一行 `Task-ID`，且等於本卡。重複、缺漏、並列他卡或只寫在標題都不算。
4. **同步 `dev` 的合併提交**　須同時符合以下條件。
   - 恰有兩個父提交，第一父提交在本卡的鏈上。先切到 `dev` 再合併回來、一次合併多個分支的都不接受。
   - 第二父提交已在目標分支的歷史內，以 compare `<第二父提交>...dev` 為 `ahead` 或 `identical` 確認。
     由它帶入的提交已合併進 `dev`，可以屬於別卡。
   - 訊息有一行本卡的 `Task-ID`。沒有 `Task-ID` 時，標題須是 git 的預設格式，例如
     `Merge remote-tracking branch 'origin/dev' into <候選分支>`。
   - 其餘新增提交都能由這些同步點到達。
5. **A 的完整 CI**　依 A 的 SHA 重讀執行紀錄，再讀完整執行最新一輪的工作，核對 SHA、執行編號、輪次與總筆數。
   必要工作流依 `dev...A` 的變更檔案判定。這份資料交給未修改的 `evaluate_full_ci_gate` 和既有失敗比對，
   須已完成、結論為 `FAILURE`，並與原卡 `ci_run_url` 相符。取消、逾時、執行中或缺項都不成立。

B 的快速檢查、執行紀錄與合併衝突不屬於 A 的證據，不影響這項判定。負責人仍須在新版解決衝突，合併閘門也照原規則擋下。
compare 最多列出 300 個變更檔案，A 的差異達到 300 檔時無法確認清單完整，會維持拒絕。

放行只把原卡接回原分支。候選、核准、CI 失敗與阻塞紀錄都保留，B 沒有取得核准，仍須重新 `handoff`、獨審並通過完整 CI。
自動合併與 `observe_candidate_drift` 的規則不變。

## 2. 核准後單次觸發方式比較

| 比較項目 | PR Label（`ci-full` → `pull_request: labeled`） | `workflow_dispatch` |
| --- | --- | --- |
| 檢出版本 | GitHub 自動建立 `refs/pull/<N>/merge`，測到與 `dev` 合併後的結果 | 預設檢出分支 `ref`（branch tip），不保證等於合併結果；需另行手動合併 `dev` |
| 檢出 SHA vs PR head SHA | 日誌可分別記錄「實際檢出 SHA（merge commit）」與「PR head SHA」 | 僅有分支 `ref`，若分支在核准後被推進，無法在觸發當下鎖定原 SHA |
| 支援 `paths:` 過濾 | 是（GitHub 原生支援 `pull_request` `paths`） | 否（必須在 workflow 內部另寫路徑判斷） |
| 與 `concurrency` 群組整合 | 快速檢查依 PR 分組，完整檢查依 workflow、PR 和 head 分組，其他標籤依 run ID 分組 | 需額外從輸入參數解析 PR 編號才能共用群組 |
| 現行 workflow 支援 | 兩份流程均接收 `labeled`。`ci-full` 啟動完整檢查，其他標籤產生 `pr-label-only` 略過紀錄 | 本 repo 目前的 `repository-validation.yml` 與 `workbench-browser.yml` 皆未宣告 `workflow_dispatch` |
| 權限需求 | 既有 `gh pr edit --add-label` / `gh label create` 即可完成 | 需額外 `actions: write` / workflow dispatch 權限 |

**結論**：採用 `ci-full` PR label 作為預設觸發方式（`trigger.method = "label", trigger.label = "ci-full"`）。若高風險改動需要在核准前手動預先觸發完整檢查，同樣是在該 PR 加上 `ci-full` 標籤（觸發 `pull_request` / `labeled`，測到與 `dev` 合併後的結果）。

### 單次觸發、耐久意圖、不確定結果查核與失敗重試（`trigger_candidate_full_ci`）

- 僅針對 `status == "integrating"`、`mutates_canonical is not False`、`reviewed_sha == candidate_sha`、PR 為 `OPEN`、`headRefOid == candidate_sha`、`baseRefName == default_branch(config)` 且尚未有 `merge_sha` 的任務執行。
- 每筆觸發綁定穩定 `operation_key`（`<repo>#pr-<number>:<candidate_sha>:<method>:<label>`），狀態持久化於 `github-bus-state.json` 的 `tasks.<task_id>.full_ci_trigger` 與 `tasks.<task_id>.full_ci_observed`（`save_bus_state` 已保留 `full_ci_trigger`、`full_ci_gate`、`full_ci_observed` 與 `full_ci_unpassable`）：
  - `full_ci_observed`：依 `(repo, pr, candidate_sha, operation_key)` 隔離保存所有在 `reconcile_candidate_lifecycle`、`trigger_candidate_full_ci` 或 `request_candidate_auto_merge` 觀測到的必要 workflow（`run_id` 非空且非無效 PR 狀態／查詢錯誤；`evaluate_full_ci_gate` 以 `workflow_runs_verified` 與 `rollup_provenance_failed` 分離「已獨立核實必要 workflow run」與「整體 `statusCheckRollup` 來源不完整」，因此無關 check 缺 metadata 仍保存經嚴格身分核對的必要 run 防重送證據，而 `workflowRuns`／`changedFiles` 查詢失敗或身分不符一律不採信）；若已有進行中的 `full_ci_trigger` 亦同步更新其 `observed_workflows`／`missing_workflows`。此紀錄僅供防重送使用，合併門檻與 `reconcile_candidate_lifecycle` 成功判定仍嚴格依當輪 `lookup_failed == false` 與 `evaluate_full_ci_gate` 完整成功判定。
  - `state = "removing_stale_label"`：偵測到舊 SHA 遺留 `ci-full` 標籤時，先持久化意圖再呼叫 `--remove-label`，區分舊標籤與新 SHA 本次送出。
  - `state = "dispatching"`：確認標籤不存在（或舊標籤已移除）後，先持久化送出意圖再呼叫 `--add-label`，避免先加標籤再寫檔導致重啟重複 remove/add。
  - `state = "unknown"`：送出 `--add-label` 後發生錯誤、逾時或回應遺失時轉入 `unknown`（依 `retry_backoff_seconds` 退避），下一輪先查核 PR 標籤：若已存在則收斂為 `triggered`（寫入 `candidate_full_ci_trigger_reconciled`），不盲目 remove/add；若不存在才安全重送。
  - `state = "triggered"`：逐筆追蹤每個必要 workflow（`required_workflows`、`observed_workflows`、`missing_workflows`），並記錄 `run_wait_deadline`（`run_appearance_timeout_seconds`，預設 `120` 秒）。
    - **零個必要 workflow 出現**（本操作從未見過任一必要 run）：期限內靜待不重複觸發；逾時後記錄 `candidate_full_ci_run_missing`，在 `max_unobserved_retries`（預設 `1`）上限內做受限 remove+add 恢復，超過則進入終態 `unobserved_timeout`（`partial_timeout: false`）。
    - **部分必要 workflow 出現**（例如 `Repository validation` 已啟動但 `Workbench browser` 尚缺；或本操作歷史 `observed_workflows` 已見過任一必要 run 而本輪暫時回傳缺漏／空清單）：同一 `operation_key` 會保留歷史 `observed_workflows`（合併本輪與既有紀錄），絕不寫入終態 `run_observed`，也不會移除或重加 `ci-full` 標籤（避免重跑已啟動的 workflow）；期限內持續查詢並更新 `observed_workflows`／`missing_workflows`（寫入 `candidate_full_ci_partial_run_observed`）；逾時仍缺時進入終態 `unobserved_timeout`（`partial_timeout: true`、`recovery_skipped_reason: "already_started_workflows_present"`，並分列歷史 `observed_workflows` 與當輪 `currently_observed_workflows`）及寫入明確 `last_error` 與 `candidate_full_ci_trigger_unobserved`。合併門檻仍嚴格依當輪完整成功判定，歷史 `observed_workflows` 不得用於放行合併。
  - `state = "run_observed"`：僅當**所有**必要 workflow 皆已出現（`missing_workflows == []`）後才進入終態（包含首次 `trigger_candidate_full_ci` 即觀測到全部必要 workflow 已在執行中的情境，`method = "existing"`、`reconciled_from = "existing_running"`／`"existing_observed"`），寫入 `candidate_full_ci_run_observed` 並持久化，避免後續暫時空清單或重啟觸發 remove/add。
  - `state = "reused_existing"` 表示沿用同版完整成功。只有下節的必要檢查遮蔽經重新查證後，才可另行恢復一次。
  - `state = "unobserved_timeout"`：全部逾時（超過 `max_unobserved_retries`）或部分逾時（已有 workflow 啟動而略過重送）時進入終態並寫入 `last_error` 與 `candidate_full_ci_trigger_unobserved`。若 `reconcile_candidate_lifecycle` 觀察到無必要 workflow 仍在執行且仍有必要 workflow 缺失，且該紀錄通過 `_same_full_ci_operation`（同時核對 `repo`、`pr`、`candidate_sha` 與 `operation_key`），才會將 `ci_status` 收斂為 `failure` 並附上逾時訊息退回 owner，避免舊 PR 的逾時誤退同 SHA 的新 PR，也避免任務永久停在 `queued`。
  - `state = "retry_pending"`：變更前唯讀查詢失敗或設定錯誤時記錄 `attempts`、`last_attempt_at`、`next_retry_at`、`last_error` 並寫入 `candidate_full_ci_trigger_failed`（含 `state`、`outcome`、`operation_key`）；退避時間依 `retry_backoff_seconds`（預設 `[30, 60, 120, 300]` 秒）重試。
- **已結束但無法通過的必要流程或工作有界收斂（`_reconcile_unpassable_full_ci`）**：
  - `evaluate_full_ci_gate` 會以 `has_unpassable_required_workflow` 標示必要 workflow 的 `skipped`（`SKIPPED`／`NEUTRAL` 結論，或 `job_skipped_or_neutral` 非 `SUCCESS` 工作）、`incomplete`（其他非 `SUCCESS` 結論，如空結論）與 `missing_jobs`（`missing_required_jobs`）。
  - `reconcile_candidate_lifecycle` 涵蓋初次觀察與觸發後兩種情境（並由 `save_bus_state` 持久化 `full_ci_unpassable` 跨重啟保留），在 `unpassable_result_timeout_seconds`（預設 `60` 秒）緩衝期內維持 `queued` 並記錄 `candidate_full_ci_unpassable_observed`，保留資料延遲後補齊（轉 `success`）、仍在跑（轉 `running`）及瞬時查詢失敗（不清除／重設期限）等正常情境。
  - 期限屆滿仍無法通過時，寫入 `candidate_full_ci_unpassable_failed` 並將 `CANDIDATE_CI_STATUS` 收斂為 `failure`，訊息載明 workflow 名稱、`run_id` 與具體原因（缺失工作／非 `SUCCESS` 工作／結束結論），將已核准任務退回 owner（`in_progress`）且不會觸發自動恢復。
- 瞬時 `candidate_pr_observation` 或 `lookup_failed` 錯誤不會覆寫既有 `triggered`／`dispatching` 狀態，確保下一輪能正常查核收斂。
- 若 `ci-full` 標籤尚未存在，`_add_full_ci_label` 會自動執行 `gh label create` 並重試一次（不走 `_LABELS_UNAVAILABLE` 靜默降級）。

### 2.1 完整成功後，必要檢查被其他標籤遮蔽

適用於 `DEV-FIX-AB28EAB4CE5AC3CD`，基線為 `61e3dff0`。#563 已將快速、完整與無關標籤分開，#610 已能診斷合併阻塞。
原卡 `FV1-UI-TRAVELER-DEV-4` 在 #607 的 head `c067f9ebb096038b38a0ca46a0253aa25ba8bb9f` 有以下先後順序，供隔離測試重播。

| 工作流 | 先完成的 `pr-full` | 後來的 `pr-label-only` |
| --- | --- | --- |
| Repository validation | `52474537110` 三項成功，包含 `validate` | `52478808179` 略過，未以 `validate` 名稱回報 |
| Workbench browser | `52474537074` 兩項成功 | `52478808162` 略過 |

`sync_github_bus` 先對帳，再執行 `trigger_candidate_full_ci`，之後才由 `request_candidate_auto_merge` 判斷分支保護。
GitHub 回報 `BLOCKED` 時，`_required_check_gap` 從執行順序推得 `required_check_superseded`。此診斷本身不能授權重送。

1. **確認缺口。** `evaluate_merge_readiness` 讀取目標分支實際保護和規則集，核對 head、base、合併狀態及審查決定。只有缺口都屬於遮蔽，且規則完整、來源相符、無其他限制時，才保存 `merge_readiness.shadowed_checks`。必要檢查缺項、失敗或仍在執行時，即使允許自動合併也不提交合併請求。
2. **下一輪重新查證。** 觸發器重讀 PR、Actions、必要工作和保護規則。原交接的 owner、獨立 reviewer、分支、SHA、世代均須匹配，核准與 CI 也須屬於該 SHA。每次標籤寫入前重讀看板。只接受同庫、同 PR、同 head、同工作流 ID 與路徑、`pull_request` 事件和完整標題。所有必要工作都須在遮蔽發生前成功結束。後續執行須能核實為略過的 `pr-label-only`，且沒有提供該必要檢查。若已恢復、另有在途執行、後續失敗或缺證，絕不以舊診斷送出。
3. **只恢復一次。** 在 `github-bus-state.json` 的 `tasks.<task_id>.full_ci_trigger` 查 `recovery`。原操作鍵加上 `:shadow:` 和交接、必要檢查、來源與遮蔽 run ID、原工作流及時間的摘要。原來的 `full_ci_observed` 繼續防止重送，恢復收據的 `observed_workflows` 從空集合開始。標籤已存在才先持久化 `removing_stale_label` 並移除一次，重新查核後先持久化 `dispatching` 才以原入口加回。原本沒有標籤時只加一次。
4. **查核未知結果。** 移除回執遺失時，查到標籤已不存在且原證據仍成立才繼續。加標籤後遇到 `unknown` 或程序中斷，下一輪只查核標籤和新執行。標籤消失不代表送出失敗。等不到新執行時記錄 `unobserved_timeout` 和缺少的工作流，不套用一般首次觸發的移加重試。不要清除收據、循環操作標籤或調整保護。
5. **確認整合。** `_candidate_full_ci_gate` 遇到已見的新執行暫時漏列會保留 `newer_workflow_not_visible`。`_require_replacement_runs` 要求每個原必要工作流都出現遮蔽之後的新完整執行，缺任一項時保留 `required_check_recovery_pending`。即使 PR 先變成 `CLEAN`，也不能混用舊成功。查到新 run 只代表 `run_observed`。各必要工作、整體檢查、分支就緒和合併前整合檢查都通過，才以 `--match-head-commit` 送出。仍受阻時查看 `merge_readiness.reason` 和 `detail`，同版不再送第二次恢復。合併 SHA 由後續對帳查回。

**接回原卡。** 本修正合併並由原生流程換版後，沿上述同步入口核對 #607 的原簽核、恢復收據、兩份新完整結果和實際合併 SHA。若換版前已有更新執行或已解除阻塞，直接追蹤現況。原卡交付與母卡外部驗收維持原流程。本節的離線資料不代表已操作或合併 #607。

## 3. 相容性與流程配合

- 目前 [Repository validation](../../../.github/workflows/repository-validation.yml) 在 PR 更新時先跑快速檢查。[Workbench browser](../../../.github/workflows/workbench-browser.yml) 的 PR 完整檢查另受路徑限制。兩者在 `dev`、`main` 推送時沿用各自原有條件。
- 同版預跑通過時沿用 `candidate_full_ci_reused`，執行中只追蹤。標籤在完整成功之前、或分支已恢復就緒時不觸發 §2.1 的恢復。
- 交審（`handoff`）與核准（`approve`）皆不需等待完整檢查；核准後完整檢查失敗時，任務退回 `in_progress` 交給 owner 修正並推送新 SHA 重新交審。
- 核准後若推送新版本：PR head drift 不會合併也不會觸發；重新 `handoff` 會清除 `reviewed_sha`、`ci_sha`、`ci_status` 與 `ci_run_url`，舊核准與舊完整檢查無法用於新版本。

## 4. 限制：未綁定看板卡的 PR

未綁定 `ai-status.json` 看板任務卡的 PR **不會經過派工器**。這類 PR 合併前須手動核對實際分支保護，對該 PR 與 `dev` 的合併結果執行完整檢查，並確認所有必要工作皆為 `SUCCESS`。不得只憑快速檢查手動合併。

## 4.5 實機探測與相容性紀錄

以下為早期版本的歷史探測與驗收，保留當時的 workflow、分支保護與測試結果。現行操作依 §1 至 §4，遮蔽修正的隔離驗證見 §6。

1. **PR #543（`e2a98bdebf6e1405e4b2e9d2110ef990dc86811f`）唯讀 `evaluate_full_ci_gate` 探測**：
   - `Repository validation` run `51984440399`（`event: pull_request`）：`required: true`、`status: running`、`reason: workflow_running`（`db-migration-lifecycle` job `160728161589` `COMPLETED` / `SUCCESS`，`db-repository-tests` `IN_PROGRESS`，`validate` `QUEUED`）。
   - `Workbench browser`：`required: false`、`status: not_required`、`reason: no_matching_paths`、`checked_files_count: 10`。
   - 判定結果：`satisfied: false`、`has_active_required_run: true`、`lookup_failed: false`。
2. **GitHub REST API HTTP 403 rate-limit fail-closed 實機觀察（`2026-12-26T17:47:42Z`）**：
   - 對 PR #543 呼叫 `candidate_pr_observation` + `evaluate_full_ci_gate` 時遭遇 REST API HTTP 403。
   - 回傳 `satisfied: false`、`lookup_failed: true`、`reason: workflow_run_lookup_failed`，如預期阻擋合併（fail-closed）。
3. **PR #542（`d3e61b11fa0f314b1913fe12ede25066a0b6f3a5`，合成 `OPEN` 狀態）現行流程相容性探測**：
   - `Repository validation` run `51976847574`：`required: true`、`status: success`、`reason: all_required_jobs_succeeded`（3/3 jobs `SUCCESS`）。
   - `Workbench browser` run `51976847579`：`required: true`、`matched_files: [".github/workflows/workbench-browser.yml"]`、`status: success`、`reason: all_required_jobs_succeeded`（2/2 jobs `SUCCESS`）。
   - PR 合併檢出 SHA：`31dd34d086d1b5abbe41d313549e70f15ca6b797` vs PR head SHA：`d3e61b11fa0f314b1913fe12ede25066a0b6f3a5`。
   - 判定結果：`satisfied: true`、`reason: all_required_workflows_succeeded`。
4. **PR #543 實機 `ci-full` label 觸發相容性探測**：
   - `gh pr edit 543 --repo ajoe734/travel-ai-platform --add-label ci-full` 成功掛上 `ci-full` 標籤（`color: 0e8a16`）。
   - 查詢 `actions/runs?head_sha=e2a98bdebf6e1405e4b2e9d2110ef990dc86811f` 仍僅有原本的 run `51984440399`，未重複觸發新執行（與現行 `on: pull_request:` 未宣告 `labeled` 相容）。
   - 測試後以 `gh pr edit 543 --repo ajoe734/travel-ai-platform --remove-label ci-full` 清除標籤，確認 `labels: []`。

## 5. §0.7 驗證證據表

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| Codex Finding 1（`bfea6aec`）：未核對 PR 目標分支與 workflow run 的 `pull_requests[*].base.ref` | `tools/development-orchestrator/github_bus.py` (`evaluate_full_ci_gate`, `trigger_candidate_full_ci`, `request_candidate_auto_merge`)、`test_github_bus.py` (`test_target_branch_mismatch_blocks_trigger_reconcile_and_merge`) | `bfea6aec` probe：`F1a baseRefName=main: merged=True gh_calls=1`、`F1b run_pr_base=main: merged=True gh_calls=1` → 修正版：`F1a baseRefName=main: merged=False gh_calls=0`、`F1b run_pr_base=main: merged=False gh_calls=0`；涵蓋 PR `baseRefName` 缺失／不符、run `pull_requests` 空陣列／缺 `base.ref`／`base.ref=main`、觸發阻擋、`full_ci_gate` 停用時仍擋下，以及 `dev`／自訂 `release` 正向通過 | `env PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=tools/development-orchestrator python3 -m unittest test_github_bus.FullCiGateAndTriggerTests -v` → `Ran 25 tests - OK` (exit 0) | 僅模擬 GitHub API；live 核對過 PR #543 run `51984440399`／`51985817639` 皆帶 `pull_requests[*].base.ref` |
| Codex Finding 2（`bfea6aec`）：rollup 缺 provenance 或 `running` 被覆寫成 `success` 並放行合併 | `tools/development-orchestrator/github_bus.py` (`evaluate_full_ci_gate`, `reconcile_candidate_lifecycle`, `_full_ci_gate_signature`)、`test_github_bus.py` (`test_running_or_incomplete_rollup_blocks_merge_and_never_reconciles_success`) | `bfea6aec` probe：`F2a missing_run_301: candidate_ci_status=running merged=True gh_calls=1`、`F2b in_progress_run_301: candidate_ci_status=running merged=True gh_calls=1` → 修正版：`F2a`／`F2b` 皆為 `candidate_ci_status=running merged=False gh_calls=0`；reconcile 保持 `running`（絕不寫 `success`），trigger 不誤標 `reused_existing`；待額外 check／run 轉 `SUCCESS` 後正向 reconcile `success` 並合併 | 同上 `Ran 25 tests - OK` (exit 0) | 僅模擬 GitHub API |
| Codex Finding 3（`bfea6aec`）：先加標籤再持久化造成重啟重複觸發，以及 add 成功但未出現 run 時無聲卡住 | `tools/development-orchestrator/github_bus.py` (`_add_full_ci_label`, `_preserved_trigger_fields`, `_record_full_ci_trigger_retry`, `trigger_candidate_full_ci`, `DEFAULT_FULL_CI_GATE`, `full_ci_gate_settings`)、`config/config.example.json`、`test_github_bus.py`（4 項新增測試：`test_trigger_persists_intent_before_label_and_crash_restart_never_duplicates`、`test_trigger_lost_response_reconciles_label_without_duplicate_resend`、`test_trigger_delayed_run_waits_then_marks_run_observed`、`test_trigger_unobserved_run_recovers_bounded_and_records_timeout`） | `bfea6aec` probe：`F3a crash_persist_restart: ops=add:ci-full,remove:ci-full,add:ci-full` → 修正版：`F3a crash_persist_restart: ops=add:ci-full`；完整驗證中斷（送出前／送出後／移除舊標籤後）、回應遺失查核、run 延遲轉 `run_observed`、逾時受限恢復與 `unobserved_timeout` 終態紀錄 | 同上 `Ran 25 tests - OK` (exit 0)；`test_github_bus.FullCiGateAndTriggerTests` + 全套 `Ran 1394 tests - OK` (exit 0) | 實機 workflow 的 `labeled` 觸發由後續 `CI-FAST-THEN-FULL-20261227` 驗證 |
| Codex Finding 1（`9f52926c`）：`trigger_candidate_full_ci` 以任一必要流程 active 就寫終態 `run_observed`，另一必要流程漏觸發會永久停在 `queued` | `tools/development-orchestrator/github_bus.py` (`_preserved_trigger_fields`, `trigger_candidate_full_ci`, `reconcile_candidate_lifecycle`)、`test_github_bus.py` (`test_partial_workflow_observation_tracks_late_second_workflow_across_restart`, `test_partial_workflow_permanent_absence_times_out_without_rerunning_started_and_fails_reconcile`) | `9f52926c` probe：`F1 (9f52926c): states=triggered->run_observed extra_obs_calls=0` → 修正版：`F1 (fixed): triggered -> triggered -> unobserved_timeout obs1= {'Repository validation': 101} miss1= ['Workbench browser'] partial_timeout= True extra_obs_calls= 1 ops= ['add:ci-full'] reconcile= failure`；涵蓋跨重啟、第二流程遲到轉 `run_observed`、永久缺席不重跑已啟動者且 `reconcile_candidate_lifecycle` 退回 `failure` | `env PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=tools/development-orchestrator python3 -B -m unittest test_github_bus.FullCiGateAndTriggerTests -v` → `Ran 29 tests - OK` (exit 0)；全套 `Ran 1398 tests - OK` (exit 0) | 僅模擬 GitHub API |
| Codex Finding 2（`9f52926c`）：`fetch_pr_changed_files` 與 `candidate_pr_observation` 未核對權威 `changedFiles` 總數，空頁／空白列可誤豁免 Workbench | `tools/development-orchestrator/github_bus.py` (`fetch_pr_changed_files_count`, `fetch_pr_changed_files`, `candidate_pr_observation`, `evaluate_full_ci_gate`)、`test_github_bus.py` (`test_pr_changed_files_count_validation_rejects_empty_truncated_invalid_and_allows_zero_or_rename`, `test_renamed_file_from_workbench_path_requires_workbench_browser`) | `9f52926c` probe：`F2 empty_page: True False no_matching_paths`、`F2 blank_filename: True False no_matching_paths` → 修正版：`F2 empty_page: satisfied= False lookup_failed= True reason= pr_files_lookup_failed`、`F2 blank_filename: satisfied= False lookup_failed= True reason= pr_files_lookup_failed`；涵蓋總數大於回傳列數截斷、空白 `filename`／`previous_filename`、缺權威總數空清單、有效零變更（`changedFiles=0`）、正常非 Workbench rename 及 Workbench rename（rename 算一列） | 同上 `Ran 29 tests - OK` (exit 0)；全套 `Ran 1398 tests - OK` (exit 0) | 僅模擬 GitHub API；live 核對 `gh pr view 543 --json changedFiles` 回傳整數 `10` |
| Codex Finding 3（`9f52926c`）：`_workflow_matches_spec` 在 manifest 同時指定 `path` 與 `name` 時仍退回只認名稱 | `tools/development-orchestrator/github_bus.py` (`_workflow_matches_spec`)、`test_github_bus.py` (`test_workflow_identity_requires_declared_path_and_name`) | `9f52926c` probe：`F3 missing_path (9f52926c): merged=True gh_calls=1` → 修正版：`F3 missing_path (fixed): merged= False gh_calls= 0`；涵蓋缺 `path`、空白／`None` `path`、同名不同 `path`、缺或錯 `name` 及完整合法資料正反例 | 同上 `Ran 29 tests - OK` (exit 0)；全套 `Ran 1398 tests - OK` (exit 0) | 僅模擬 GitHub API；live 核對 PR #543 run `51987285125` 含完整 `name` 與 `path` |
| Codex Finding 1（`1141a9f1`）：已看到部分流程後，下一次查詢暫時缺漏／回傳空清單仍會移除並重加 `ci-full` 標籤 | `tools/development-orchestrator/github_bus.py` (`trigger_candidate_full_ci`)、`test_github_bus.py` (`test_partial_workflow_transient_empty_preserves_history_and_times_out_without_retrigger`) | `1141a9f1` probe：`F1: T+10 obs={'Repository validation': 101} \| T+610 state=triggered obs={} partial_timeout=None ops=['add:ci-full', 'remove:ci-full', 'add:ci-full'] remove=1 add=2 reconcile=None` → 修正版：`F1: T+10 obs={'Repository validation': 101} \| T+610 state=unobserved_timeout obs={'Repository validation': 101} cur_obs={} partial_timeout=True ops=['add:ci-full'] remove=0 add=1 reconcile=failure`；涵蓋跨重啟保留歷史 `observed_workflows`、分列 `currently_observed_workflows`、暫時空清單後兩者補齊轉 `run_observed`、合併仍依當輪嚴格拒絕空清單，以及從未見過 run 時維持有限重試 | `env PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=tools/development-orchestrator python3 -B -m unittest test_github_bus.FullCiGateAndTriggerTests -v` → `Ran 32 tests - OK` (exit 0)；全套 `Ran 1401 tests - OK` (exit 0) | 僅模擬 GitHub API、時鐘與狀態持久化 |
| Codex Finding 1 續修（`525d0282`，沿用 `1141a9f1` F1）：正式輪詢路徑 `reconcile` → `trigger` 遺失已見部分 run 紀錄，且首次 `trigger` 見全部 running 未持久化導致空清單重送 | `tools/development-orchestrator/github_bus.py` (`save_bus_state`, `_INVALID_OBSERVATION_GATE_REASONS`, `_full_ci_operation_key`, `_extract_observed_required_workflows`, `_same_full_ci_operation`, `_load_prior_observed_workflows`, `_record_full_ci_observed_workflows`, `_record_full_ci_trigger_retry`, `trigger_candidate_full_ci`, `reconcile_candidate_lifecycle`, `request_candidate_auto_merge`)、`test_github_bus.py` (`test_does_not_retrigger_while_required_workflow_is_running`, `test_reconcile_observed_partial_run_survives_trigger_empty_and_restart_without_retrigger`, `test_initial_trigger_all_running_persists_across_restart_and_blocks_empty_retrigger`, `test_observed_history_isolation_across_sha_pr_and_never_seen_bounded_retry`) | `525d0282` probe：`PathA (525d0282): after_reconcile_obs={} T+610_state=triggered partial_timeout=None ops=['add:ci-full', 'remove:ci-full', 'add:ci-full']`、`PathB (525d0282): after_first_trigger=None T+10_state=triggered ops=['remove:ci-full', 'add:ci-full']` → 修正版：`PathA (fixed): after_reconcile_obs={'Repository validation': 101} T+610_state=unobserved_timeout partial_timeout=True ops=['add:ci-full']`、`PathB (fixed): after_first_trigger_state=run_observed after_first_obs={'Repository validation': 101} T+10_state=run_observed ops=[]`；涵蓋跨 `reconcile`/`trigger`/重啟、`reconcile` 先於 `trigger`、首次全部 running 持久化、合併仍嚴格依當輪成功判定、從未見 run 有限重試，以及不同 SHA／PR 隔離 | `env PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=tools/development-orchestrator python3 -B -m unittest test_github_bus.FullCiGateAndTriggerTests -v` → `Ran 35 tests - OK` (exit 0)；全套 `Ran 1404 tests - OK` (exit 0)；`control_plane/tests` `Ran 115 tests - OK` (exit 0) | 僅模擬 GitHub API、時鐘與狀態持久化；新候選 hosted CI 由 GitHub bus 收錄 |
| Codex Finding 2（`1141a9f1`）：必要流程或工作已結束但缺漏、略過、neutral 或空結論時永久停在 `queued` | `tools/development-orchestrator/github_bus.py` (`DEFAULT_FULL_CI_GATE`, `_UNPASSABLE_COMPLETED_WORKFLOW_STATUSES`, `full_ci_gate_settings`, `save_bus_state`, `_full_ci_gate_signature`, `evaluate_full_ci_gate`, `_reconcile_unpassable_full_ci`, `reconcile_candidate_lifecycle`)、`config/config.example.json`、`test_github_bus.py` (`test_unpassable_completed_workflow_or_jobs_converge_to_failure_with_reason`, `test_unpassable_settle_window_preserves_delayed_backfill_running_and_success`) | `1141a9f1` probe：`F2 missing_jobs/skipped_job/neutral_workflow: trigger_state=run_observed statuses=['queued', 'queued'] gh_calls=0` → 修正版：三者皆 `trigger_state=run_observed statuses=['queued', 'failure'] gh_calls=0`，明確訊息載明 `Repository validation (run 101)` 與缺失工作／非 `SUCCESS` 工作／`NEUTRAL` 結論；涵蓋初次觀察與觸發後、跨重啟持久化 `full_ci_unpassable`、端到端退回 `in_progress`（`awaiting_ci_recovery=False`）、資料延遲補齊轉 `success` 合併、轉 `running`、第二流程仍在跑不誤殺及瞬時查詢失敗不重設期限 | 同上 `Ran 32 tests - OK` (exit 0)；全套 `Ran 1401 tests - OK` (exit 0)；`control_plane/tests` `Ran 115 tests - OK` (exit 0) | 僅模擬 GitHub API、時鐘與狀態持久化；緩衝秒數預設 `60` 秒 |
| Codex Finding 1 續修（`a45a0153`，沿用 `1141a9f1`／`525d0282` 防重送缺陷）：無關 check 缺 metadata 導致 `lookup_failed=True` 時丟棄已核實必要 run，後續空清單重送 | `tools/development-orchestrator/github_bus.py` (`evaluate_full_ci_gate`, `_extract_observed_required_workflows`, `_record_full_ci_trigger_retry`, `trigger_candidate_full_ci`)、`test_github_bus.py` (`test_unrelated_check_missing_metadata_preserves_verified_required_run_without_retrigger`) | `a45a0153` probe：`F1 (a45a0153): t10_obs=None t10_trig=triggered t610_trig=triggered ops=['add:ci-full', 'remove:ci-full', 'add:ci-full']` → 修正版：`F1 (fixed): t10_obs={'Repository validation': 101} t10_trig=run_observed t610_trig=run_observed ops=['add:ci-full']`；涵蓋跨重啟與 JSON roundtrip、reconcile 部分觀測＋check 301 缺 metadata、首次 trigger 全 running＋check 301 缺 metadata、合併仍嚴格阻擋、`reconcile` 維持 `running`、身分不符（錯 `head_sha`／缺 `path`／錯 `base.ref`）不採信與未見 run 有限重試 | `env PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=tools/development-orchestrator python3 -B -m unittest test_github_bus.FullCiGateAndTriggerTests -v` → `Ran 37 tests - OK` (exit 0)；全套測試與靜態檢查結果見下方摘要 | 僅模擬 GitHub API、時鐘與狀態持久化；新候選 hosted CI 由 GitHub bus 收錄 |
| Codex Finding 2（`a45a0153`）：`reconcile_candidate_lifecycle` 消費 `unobserved_timeout` 只比 SHA，舊 PR 542 逾時誤退同 SHA 新 PR 543 | `tools/development-orchestrator/github_bus.py` (`reconcile_candidate_lifecycle`)、`test_github_bus.py` (`test_old_pr_unobserved_timeout_does_not_fail_new_pr_with_same_sha`) | `a45a0153` probe：`F2 (a45a0153): called=True ci_status=failure msg='Full-CI required workflow(s) missing after trigger timeout on PR #543 (111111111111): old PR 542'` → 修正版：`F2 (fixed): reconcile_called=False ops=['add:ci-full'] pr=543 state=triggered`；涵蓋異 PR 同 SHA 先 `reconcile`（`queued` 不退修、`running` 收斂 `queued`）後可觸發 PR 543，以及本 PR 543 真逾時仍收斂 `failure` | 同上 `Ran 37 tests - OK` (exit 0) | 僅模擬 GitHub API、時鐘與狀態持久化 |
| 只過快速檢查／沒觸發／略過／neutral／取消／缺工作／版本或事件或 PR 不符／查詢失敗都不會合併 | `tools/development-orchestrator/github_bus.py` (`evaluate_full_ci_gate`, `reconcile_candidate_lifecycle`, `request_candidate_auto_merge`)、`tools/development-orchestrator/test_github_bus.py` (`FullCiGateAndTriggerTests`) | 舊版（`42bd8fa5`）：`FAILED (failures=19, errors=2)` (exit 1) → 修正版：37/37 通過 (exit 0) | `env PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=tools/development-orchestrator python3 -B -m unittest test_github_bus.FullCiGateAndTriggerTests -v` (exit 0) | 無 |
| 核准後同一 SHA 只觸發一次、重啟不重複、沿用既有成功、失敗退避重試與紀錄 | `tools/development-orchestrator/github_bus.py` (`trigger_candidate_full_ci`, `save_bus_state`, `_record_full_ci_trigger_retry`, `_record_full_ci_observed_workflows`)、`test_github_bus.py` | 含重啟重載、耐久意圖、回應遺失收斂、stale label 移除重加、缺 label 建立、失敗退避重試、`candidate_full_ci_reused`、run 延遲／逾時恢復、跨 `reconcile`/`trigger`/重啟保存 `full_ci_observed`（含無關 check 缺 metadata 時保留已核實必要 run）、首次全部 running 持久化 `run_observed`、SHA/PR 隔離、異 PR timeout 隔離、逐流程部分觀察（含暫時回傳空清單保留歷史不重送）與逾時不重跑已啟動者及已核准失敗後不自動恢復測試全數通過 | `env PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=tools/development-orchestrator python3 -B -m unittest discover -s tools/development-orchestrator -p 'test_*.py' -q` → `Ran 1406 tests - OK` (exit 0) | 實機 workflow 的 `labeled` 觸發由後續 `CI-FAST-THEN-FULL-20261227` 驗證 |
| 核准後推新版本使核准與舊完整檢查失效 | `tools/development-orchestrator/test_github_bus.py` (`test_full_lifecycle_repush_invalidates_old_approval_and_full_ci`, `test_approved_candidate_ci_failure_is_not_auto_recovered`)、`test_ai_status.py` (`test_new_handoff_or_head_drift_after_approval_invalidates_review_and_full_ci`) | 完整流程驗證 v1 核准後推 v2 阻擋合併與觸發、重新 handoff 清除 `reviewed_sha`/`ci_*`、舊 SHA run 被拒並重觸發 v2；已核准失敗候選（`reviewed_sha` 已設）確認 `awaiting_ci_recovery` 為 `False` 且不會被自動恢復；通過 | 同上 `Ran 1406 tests - OK` (exit 0) | 無 |
| 交審與核准不需等待完整檢查且規則與提示一致 | `tools/development-orchestrator/templates/wakeup.txt`, `templates/github_review_pr.md`, `AI_COLLABORATION_GUIDE.md`, `SUPERVISOR_OPERATING_MODEL.md`, `test_ai_status.py`, `test_supervisor.py` | `handoff`/`approve` 在無 CI/`queued`/`running` 狀態皆成功；`review_ready_dispatch` 不等待 `ci_status`；prompt 文案一致性測試與 `validate_repository.py` 通過 | `Ran 1406 tests - OK`、`Ran 115 tests - OK`、`python3 -B scripts/validate_repository.py`（12 原檔、1576 連結、5 JS，exit 0）、`python3 -B scripts/check_secret_hygiene.py`（exit 0） | 無 |
| 與現行流程相容並附實際執行紀錄 | §4.5 實機紀錄：PR #543 `evaluate_full_ci_gate` + HTTP 403 fail-closed + `ci-full` label 不重複觸發、PR #542 合成 `OPEN` 相容探測（run `51976847574` / `51976847579`） | 實機探測全部符合預期：`not_required` 明確記錄、HTTP 403 fail-closed、PR #542 5/5 通過、`ci-full` label 未重複觸發；另註記已合併歷史 PR #542 run `51976847574` 的 `pull_requests` 為空陣列，本修正對開放 PR 採 fail-closed 要求 `pull_requests[*].base.ref`（PR #543 run `51984440399`／`51985817639`／`51987285125` 實測皆有） | 見 §4.5 | `dev` 尚未啟用分支保護（已知限制）；最終 candidate SHA 的 hosted `Repository validation` 交審時為 pending，由 GitHub bus 收錄 |
| 派工器既有測試全數通過且未放寬斷言 | `test_github_bus.py`（同步 `view_argv`／`_try_auto_merge`／`test_renamed_file_from_workbench_path_requires_workbench_browser`／`test_full_lifecycle_repush_invalidates_old_approval_and_full_ci` 的 `changedFiles` 契約；補強 `test_does_not_retrigger_while_required_workflow_is_running` 並新增 4 項 `9f52926c`、3 項 `1141a9f1`、3 項 `525d0282` 與 2 項 `a45a0153` 退修回歸）、`test_supervisor.py`（補齊 `pull_requests[*].base.ref: "dev"`，斷言未放寬） | 全套 orchestrator + control-plane 通過 | `Ran 1406 tests - OK` (exit 0)；`control_plane/tests`: `Ran 115 tests - OK` (exit 0) | 無 |
| 由不同模型家族對同一 SHA 獨立審查且完整 CI 通過 | Owner: `Antigravity`；Reviewer: `Codex` | 交接給 `Codex` 獨立複審；最終 candidate SHA 的 hosted CI pending，依規則交審不等待完整檢查 | PR #543 | 待 `Codex` 審查與 GitHub bus 收錄最終 SHA 完整 CI |

## 6. 遮蔽恢復驗收紀錄（DEV-FIX-AB28EAB4CE5AC3CD）

程式位置為 [github_bus.py](../github_bus.py)，案例在 [test_github_bus.py](../test_github_bus.py) 的 `RequiredCheckRecoveryTests`。
`455f9757` 草稿的三個分類案例已由 #563 收錄，沿用原有測試。此處由 #610 的就緒測試資料擴充雙工作流，保護來源欄位依 [GitHub GraphQL schema](https://github.com/octokit/graphql-schema/blob/master/schema.graphql) 的 `requiredStatusChecks`、`app.slug` 與 `integrationId`。
離線重播使用隔離看板和實際 bus 檔案，每輪重新載入。替換 GitHub I/O、時鐘、活動記錄輸出與本機整合探測，保留同步順序、看板交易、判讀、觸發和存取收據的正式程式。

| 觸發情境與驗收 | 原始碼位置 | 舊版重現與修正結果 | 驗證依據及限制 |
| --- | --- | --- | --- |
| 完整成功後遮蔽，連續四輪停滯 | `_required_check_gap`、`evaluate_merge_readiness`、`trigger_candidate_full_ci` | 基線 `61e3dff0` 加重現測試的 `7b12a544` 退出 1，診斷正確但零恢復。修正後一筆操作，先記意圖再移加各一次，仍受阻時零合併 | `test_shadow_after_success_recovers_once_through_sync`，使用 §2.1 四個 run ID |
| 跨庫、缺證、換版及撤銷 | `candidate_pr_for_task`、`_current_approval`、`_shadow_recovery_proof` | `2b1c35c8` 移除後撤銷仍加回。`e97333b4` 會重綁跨庫同號 PR。`b301085a` 未拒絕關聯 head 衝突或無檢查列的新失敗。各舊版重播退出 1，修正後均拒絕 | `test_warm_diagnosis_cannot_authorize_a_changed_snapshot`、移除與加回間的撤銷和換 head 案例。規則集限定未知 integration 時只診斷 |
| 重啟、遺失回執、已有較新執行 | `full_ci_trigger.recovery`、`_candidate_full_ci_gate` | `e97333b4` 暫時漏列已見新執行會重送，退出 1。修正後維持已知版本，失去回執、逾時、再加無關標籤均不重送 | `test_known_newer_run_temporarily_missing_cannot_restore_old_result`、`test_process_exit_between_add_and_receipt_reads_durable_intent` 及兩個回執遺失案例 |
| 沿用正常預跑、快速檢查與失敗處理 | `evaluate_full_ci_gate`、`reconcile_candidate_lifecycle` | 先標籤後成功或已解除阻塞均零重送。失敗回原負責人。`0c0989f8` 在取消後未接回同版成功，退出 1，修正後沿原取消查核恢復 | `FullCiGateAndTriggerTests` 與 `test_cancelled_replacement_can_still_reconcile_manual_same_head_success` |
| 新完整結果及保護均滿足才整合 | `_require_replacement_runs`、`request_candidate_auto_merge` | `0c0989f8` 缺必要檢查仍可排入合併，退出 1。修正後缺項、只有部分新結果、只有分支就緒、只有新完整成功均零合併，兩者齊備才送一次並於下一輪查回 merge SHA | `test_clean_without_both_replacements_never_reuses_old_success`、`test_missing_required_check_cannot_be_queued_even_if_auto_merge_allowed` 及雙工作流案例。隔離測試未操作真實 PR |
| 操作文件、同版獨審與完整 CI | 本文 §2.1、本卡 handoff 及 candidate lifecycle | 程式與測試版 `a556f0b9` 的本機結果見下。交審提交另含本文，最終 SHA、快速檢查及遠端核對見本卡 handoff | Claude2 獨審與核准後同版完整 CI、合併及原卡接回待原流程收證。未驗證真實供應商、資料庫、瀏覽器或部署 |

在儲存庫根目錄執行下列命令。退出碼均為 0，18 項恢復案例包含在 535 項回歸內。

```bash
export PYTHONPATH=tools/development-orchestrator
python3 -B -m unittest test_github_bus.RequiredCheckRecoveryTests -q  # 18
python3 -B -m unittest test_github_bus test_ai_status test_supervisor -q  # 535
python3 -B -m unittest discover -s tools/development-orchestrator/control_plane/tests -p 'test_*.py' -q  # 117
python3 -B -m pytest -q -p no:cacheprovider tests/ci/test_ci_fast_then_full_workflows.py  # 8
```

## 7. 瀏覽器依賴漏選驗收（DEV-FIX-09F52C4063A0A670）

從 `origin/dev@c34c9741` 接回 `FV1-RETIRE-DUPLICATES` 收斂草稿 `c34c9741..dc42c64a` 的瀏覽器依賴、
安裝約束與閘門案例，保留作者 ajoe734。接回位置為 §1 的工作流、預設值、範例與下表兩份測試。
原卡仍負責工作台及外部驗收，本次未套用其 Makefile、其他建置或產品變更。

| 觸發情境及驗收 | 程式依據 | 舊版與修正結果 | 驗證範圍 |
| --- | --- | --- | --- |
| 鎖檔、DB 輔助模組、Full V1 輔助模組各自漏選 | [FullCiGateAndTriggerTests](../test_github_bus.py) 的 `test_browser_api_dependencies_require_both_workbench_jobs` → `request_candidate_auto_merge` | `a6cea06a` 只有測試，沿用基線程式。缺流程、只剩前端、只剩 API 共 9 次錯放行，退出 1。`d783ae52` 重跑通過 | `a571c8f2` 另驗空工作、舊 SHA、任一項失敗或略過。拒絕時合併命令零次。五項成功才綁 head 提出一次，重載狀態後不重送 |
| 路徑與設定 | `fetch_pr_changed_files`、`matching_workflow_paths`、`full_ci_gate_settings`、[工作流契約](../../../tests/ci/test_ci_fast_then_full_workflows.py) | 兩處 17 條路徑一致，原七個逐檔條目已移除，原檔皆由目錄涵蓋。範例無重複覆寫，非空自訂清單優先 | 新增巢狀檔、修改、雙向改名、純工具、工具混合依賴均驗證。保留 #597 快速與完整檢查分流、#610 合併就緒與 #613 遮蔽恢復 |
| 間接匯入及鎖定環境 | `decision_shop` 經 `test_demand_revision` 和 `test_fulfillment_workflow` 載入 `scripts/full_v1_recovery.py`。另從 `test_thread_content_pg` 的函式內匯入經 `test_cross_channel_knowledge` 和 `test_ragflow_retrieval` 靜態追到 `scripts/ragflow_holdout.py` | 主線的 Python 匯入語法樹遞迴追蹤含 248 個庫內相依檔（不含入口）。修正後全命中。依工作流建置 Python 3.12.3 venv，`pip check` 與 `pip freeze --all` 對鎖檔差異皆退出 0 | 靜態分析包含未執行的函式。實際匯入含入口共 229 個庫內模組，其中 28 個在 `tests/db`、13 個在 `tests/full_v1`。未啟動伺服器 |
| 匯入時讀取的契約 | `specs/full_v1/shared/validation.py`、`services/authorization/errors.py`、`connectors/voice_gateway/schema_validator.py`、`services/workbench/schema_validation.py` | `aef32725` 另讀 18 份檔案，漏選 15 份。加入 `test_contracts_read_when_importing_api_fixture_require_browser` 後 5 個代表案例錯放行，退出 1。`a571c8f2` 全部通過，重查無遺漏 | 只擴充實際使用的 schema 與錯誤碼範圍。下方探測以匯入程序的模組和開檔紀錄核對 |
| 同版獨審、完整 CI、合併與接回 | 本卡 handoff 與 candidate lifecycle | 交審 SHA、PR head、快速檢查與實際檢出 SHA 以本卡交審紀錄為準 | 待 Claude2 獨審、核准後同版完整 CI 與合併。合併後由原生換版入口核對載入版本、有效設定與實際選案，回報原卡避免重套 |

程式與測試版 `a571c8f2` 在庫根執行以下檢查，皆退出 0。合併測試替換 GitHub I/O、活動紀錄與本機預合併探測，
保留正式閘門與送出判定。未在本機執行 PostgreSQL、瀏覽器、供應商或部署。

```bash
export PYTHONPATH=tools/development-orchestrator
python3 -B -m unittest test_github_bus.FullCiGateAndTriggerTests -q  # 56
python3 -B -m unittest test_github_bus.MergeReadinessTests test_github_bus.RequiredCheckRecoveryTests -q  # 50
python3 -B -m unittest test_github_bus -q  # 176，含前兩組
python3 -B -m pytest -q -p no:cacheprovider tests/ci/test_ci_fast_then_full_workflows.py  # 9
python3 scripts/validate_repository.py
```

在已按工作流安裝依賴的 venv，從庫根以獨立程序重查匯入。只載入模組，不呼叫 `main()`。

```bash
python3 -B - <<'PY'
import os, subprocess, sys
tracked = set(subprocess.check_output(["git", "ls-files", "-z"], text=True).split("\0"))
reads = set()
def record(event, args):
    if event == "open" and isinstance(args[0], (str, os.PathLike)):
        path = os.path.relpath(args[0])
        if path in tracked:
            reads.add(path)
sys.addaudithook(record)
import tests.full_v1_browser.api_server
loaded = {os.path.relpath(m.__file__) for m in tuple(sys.modules.values()) if getattr(m, "__file__", None)} & tracked
inputs = loaded | reads
sys.path.insert(0, "tools/development-orchestrator")
from github_bus import DEFAULT_WORKBENCH_BROWSER_PATHS, matching_workflow_paths
missing = inputs - set(matching_workflow_paths(sorted(inputs), DEFAULT_WORKBENCH_BROWSER_PATHS))
print(len(loaded), len(inputs - loaded), sorted(missing))
assert not missing
PY
```

## 8. 已推送續修提交的復工驗收（DEV-FIX-92ACCFF336A5EDB2）

原卡是 `FV1-UI-OPERATIONS-DEV-9`，原交付與外部驗收不變。規則見 §1「完整 CI 失敗後已推送續修提交」。
開工時 `origin/dev@e391ed11` 沒有同一修正。舊版指該基線的 `github_bus.py`。

| 驗收項 | 程式與測試 | 舊版與修正結果 | 驗證範圍 |
| --- | --- | --- | --- |
| 1. A 失敗、head 已是 B 時可以復工 | `confirmed_candidate_failure`、`_superseded_candidate_observation`。[隔離看板](../test_ai_status.py)的 `test_owner_push_after_reviewed_failure_resumes_on_the_original_branch` 走 `supervisor-plan` 內的 `resume-blocked` | 同一批測試搭配舊版，復工遭拒並報錯。修正後為 `in_progress`，`execution_branch` 是原分支 | 另以唯讀查詢核對 #647。候選 `9837b1b1`、head `cbbbba6a`，舊版回傳 `None`，修正版回傳 `52968885617` 的 `validate` 失敗工作 `163999724209`。沒有對原卡執行復工 |
| 2. 只接受同卡直系後繼，並以 A 的完整 CI 為準 | `_is_owned_successor`、`_candidate_jobs_as_checks`。[判定測試](../test_github_bus.py)的 `test_owner_repair_after_push_uses_the_reviewed_candidates_own_failure`、`..._accepts_only_verified_dev_syncs`、`..._reads_the_latest_full_run_of_the_candidate` | 舊版對後繼一律回傳 `None`。修正版接受單筆、多筆、分頁及三種同步 `dev` 的合併 | B 的快速檢查失敗、執行中、尚無檢查，以及 A 的快速檢查被取消，都不影響結果 |
| 3. 其他情況維持拒絕 | `..._relation_and_old_result_matrix` 對照五種關係（相同、後繼、分岔、落後、混入他卡）和四種結果（失敗、取消、逾時、執行中）。另有 `..._needs_one_matching_task_id_on_every_commit`、`..._refuses_incomplete_or_changed_evidence` | 20 種組合只有「相同＋失敗」和「後繼＋失敗」放行 | `test_owner_push_without_proof_leaves_board_and_log_unchanged` 以 11 種情境確認看板、活動紀錄與摘要檔不變 |
| 4. 保留歷史，新版重新交審 | 同驗收 1 的隔離看板測試 | 候選、核准、CI 失敗及回執逐欄相同，阻塞改為已解決。重送 A 遭拒，交審 B 後舊核准與舊 CI 結果清除 | 交審時的本機 SHA 解析以替身提供 |
| 5. 既有行為不變 | `test_owner_repair_needs_the_latest_completed_same_pr_failure`、`FullCiGateAndTriggerTests` 及候選差異測試 | 沒有刪改原有斷言。`evaluate_full_ci_gate` 和 `observe_candidate_drift` 沒有修改 | 派工器整套 `unittest` |
| 6. 同版完整 CI 與獨審 | 本卡交審紀錄 | 交審 SHA 與本機結果以交審紀錄為準 | 待 Antigravity 獨審，核准後才觸發完整 CI |

單元測試只替換 GitHub 查詢的回傳內容，判定與看板交易都是正式程式。從庫根執行：

```bash
python3 -B -m unittest discover -s tools/development-orchestrator -p 'test_*.py'
python3 scripts/validate_repository.py
```

2027-01-01 合併 `origin/dev@2691206b` 後的版本是 `c34082b4`，在本機直接執行的結果如下。

- 派工器整套 1,638 項全部通過，退出 0。先前因磁碟用量超過 85% 而失敗的情況，已由 `DEV-FIX-FFE34B01C7AA0E9A`（#649）隔離，不必再替換磁碟讀值。
- `validate_repository.py` 通過，退出 0。
- `5a0a0676` 的快速檢查 `53026229634` 有 23 項商家測試失敗，原因是測試時刻過期，已由 `DEV-FIX-9EDC5C2523458903`（#654）修正。
  以 `db/requirements.txt` 的套件重跑所屬三個測試檔，106 項全部通過，包含原本失敗的 23 項。
- 新測試搭配 `2691206b` 的 `github_bus.py` 時，相關 20 項有 6 個失敗與 1 個錯誤，隔離看板的 `resume-blocked` 遭拒。修正版 20 項全部通過。
- 再次唯讀查詢 #647，舊版仍回傳 `None`，修正版仍回傳 `163999724209`。

**接回原卡。** 合併並換版後，由 Supervisor 對 `FV1-UI-OPERATIONS-DEV-9` 重送管理交易內的 `resume-blocked`，
同時補上連線檔的寫入範圍。原卡的連線檔缺口和 4 項資料庫失敗仍由原負責人處理。
