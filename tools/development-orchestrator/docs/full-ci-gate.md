# Full-CI Gate & Post-Approval Trigger (`CI-FULL-GATE-DISPATCHER-20261227`)

本文件說明 `tools/development-orchestrator/github_bus.py` 的完整檢查（full-CI）明確清單閘門、核准後單次觸發機制、觸發方式比較、現行流程相容性與 §0.7 驗證證據表。

## 1. 明確完整檢查清單（Manifest）

預設值定義於 `github_bus.DEFAULT_FULL_CI_GATE`（範例設定見 `tools/development-orchestrator/config/config.example.json` 的 `github_bus.full_ci_gate`）：

| Workflow 名稱 | 流程檔路徑 | 允許事件 | 必要 Jobs | 條件 |
| --- | --- | --- | --- | --- |
| `Repository validation` | `.github/workflows/repository-validation.yml` | `pull_request` | `validate`, `db-migration-lifecycle`, `db-repository-tests` | 必跑 |
| `Workbench browser` | `.github/workflows/workbench-browser.yml` | `pull_request` | `workbench-browser`, `workbench-api-browser` | 依既有 `paths`（含 `filename` 與 `previous_filename`）判定 |

### Fail-closed 判定規則（`evaluate_full_ci_gate`）

自動合併（`request_candidate_auto_merge`）與已核准 `integrating` 狀態收斂（`reconcile_candidate_lifecycle`）必須同時滿足：

1. PR 狀態為 `OPEN`、無合併衝突（`mergeStateStatus != DIRTY`）、`headRefOid == candidate_sha`，且 PR 目標分支 `baseRefName` 須等於設定的 `default_branch(config)`（例如 `dev`；若 `full_ci_gate` 停用，`request_candidate_auto_merge` 仍獨立核對 `baseRefName`）。
2. `workflowRuns` 與 `pulls/{N}/files` 查詢皆成功且格式合法（任何查詢失敗一律視為 `lookup_failed`，禁止合併）。`candidate_pr_observation` 一併取得權威 `changedFiles` 整數總數；`fetch_pr_changed_files` 逐列驗證 `filename`（及非 `None` 的 `previous_filename`）為非空白字串，並核對原始檔案列數等於權威總數（rename 算一列）。缺頁、截斷、空白／無效列或缺少權威總數的空清單一律失敗（`pr_files_lookup_failed`／`pr_files_lookup_invalid`），不得豁免 `Workbench browser`；僅當權威 `changedFiles=0` 且無列時才認定有效零變更。
3. 針對 `Workbench browser`，逐筆核對 PR 變更檔案（含 rename 的 `previous_filename`）是否命中 `DEFAULT_WORKBENCH_BROWSER_PATHS`；未命中時明確寫入紀錄 `required: false, reason: "no_matching_paths", checked_files_count: <N>`，不可只因工作沒出現就放行。
4. 每個必要 workflow 須存在符合 `_workflow_matches_spec`（manifest 宣告的 `path` 與 `workflow` 名稱皆須嚴格相等，缺 `path` 或名稱不符一律拒絕，不可退回只認名稱）、`head_sha == candidate_sha`、`head_branch`、`event in allowed_events`、`pull_requests`（非空且包含該 PR 編號，同時該 PR 項目的 `base.ref == default_branch(config)`；空陣列或缺 `base.ref` 一律拒絕）的最新一筆 run，且其狀態為 `COMPLETED`、結論為 `SUCCESS`。
5. 每個必要 job 須對應到該最新 `run_id`（不可沿用舊 run），且狀態為 `COMPLETED`、結論為 `SUCCESS`。`SKIPPED`、`NEUTRAL`、`CANCELLED`、`FAILURE`、缺漏或進行中一律擋下合併。
6. 完整保留既有 `statusCheckRollup` 成功條件與 provenance 檢查（`latest_workflow_checks`）：只要 rollup 有失敗、`running`/pending、或任一 check 缺 workflow run metadata（`lookup_failed: true` / `check_rollup_provenance_incomplete`），`evaluate_full_ci_gate` 必回傳 `satisfied: false`、`reconcile_candidate_lifecycle` 不可寫成 `success`（保留 `running`），自動合併必阻擋。

## 2. 核准後單次觸發方式比較

| 比較項目 | PR Label（`ci-full` → `pull_request: labeled`） | `workflow_dispatch` |
| --- | --- | --- |
| 檢出版本 | GitHub 自動建立 `refs/pull/<N>/merge`，測到與 `dev` 合併後的結果 | 預設檢出分支 `ref`（branch tip），不保證等於合併結果；需另行手動合併 `dev` |
| 檢出 SHA vs PR head SHA | 日誌可分別記錄「實際檢出 SHA（merge commit）」與「PR head SHA」 | 僅有分支 `ref`，若分支在核准後被推進，無法在觸發當下鎖定原 SHA |
| 支援 `paths:` 過濾 | 是（GitHub 原生支援 `pull_request` `paths`） | 否（必須在 workflow 內部另寫路徑判斷） |
| 與 `concurrency` 群組整合 | 同 PR 使用 `pr-<number>`，推新版本可自動取消舊執行 | 需額外從輸入參數解析 PR 編號才能共用群組 |
| 現行 workflow 支援 | 本 repo 目前未設 `labeled` 型別，加上標籤不會造成重複執行（相容） | 本 repo 目前的 `repository-validation.yml` 與 `workbench-browser.yml` 皆未宣告 `workflow_dispatch` |
| 權限需求 | 既有 `gh pr edit --add-label` / `gh label create` 即可完成 | 需額外 `actions: write` / workflow dispatch 權限 |

**結論**：採用 `ci-full` PR label 作為預設觸發方式（`trigger.method = "label", trigger.label = "ci-full"`）。若高風險改動需要在核准前手動預先觸發完整檢查，同樣是在該 PR 加上 `ci-full` 標籤（觸發 `pull_request` / `labeled`，測到與 `dev` 合併後的結果）。

### 單次觸發、耐久意圖、不確定結果查核與失敗重試（`trigger_candidate_full_ci`）

- 僅針對 `status == "integrating"`、`mutates_canonical is not False`、`reviewed_sha == candidate_sha`、PR 為 `OPEN`、`headRefOid == candidate_sha`、`baseRefName == default_branch(config)` 且尚未有 `merge_sha` 的任務執行。
- 每筆觸發綁定穩定 `operation_key`（`<repo>#pr-<number>:<candidate_sha>:<method>:<label>`），狀態持久化於 `github-bus-state.json` 的 `tasks.<task_id>.full_ci_trigger`（`save_bus_state` 已保留 `full_ci_trigger` 與 `full_ci_gate`）：
  - `state = "removing_stale_label"`：偵測到舊 SHA 遺留 `ci-full` 標籤時，先持久化意圖再呼叫 `--remove-label`，區分舊標籤與新 SHA 本次送出。
  - `state = "dispatching"`：確認標籤不存在（或舊標籤已移除）後，先持久化送出意圖再呼叫 `--add-label`，避免先加標籤再寫檔導致重啟重複 remove/add。
  - `state = "unknown"`：送出 `--add-label` 後發生錯誤、逾時或回應遺失時轉入 `unknown`（依 `retry_backoff_seconds` 退避），下一輪先查核 PR 標籤：若已存在則收斂為 `triggered`（寫入 `candidate_full_ci_trigger_reconciled`），不盲目 remove/add；若不存在才安全重送。
  - `state = "triggered"`：逐筆追蹤每個必要 workflow（`required_workflows`、`observed_workflows`、`missing_workflows`），並記錄 `run_wait_deadline`（`run_appearance_timeout_seconds`，預設 `120` 秒）。
    - **零個必要 workflow 出現**（本操作從未見過任一必要 run）：期限內靜待不重複觸發；逾時後記錄 `candidate_full_ci_run_missing`，在 `max_unobserved_retries`（預設 `1`）上限內做受限 remove+add 恢復，超過則進入終態 `unobserved_timeout`（`partial_timeout: false`）。
    - **部分必要 workflow 出現**（例如 `Repository validation` 已啟動但 `Workbench browser` 尚缺；或本操作歷史 `observed_workflows` 已見過任一必要 run 而本輪暫時回傳缺漏／空清單）：同一 `operation_key` 會保留歷史 `observed_workflows`（合併本輪與既有紀錄），絕不寫入終態 `run_observed`，也不會移除或重加 `ci-full` 標籤（避免重跑已啟動的 workflow）；期限內持續查詢並更新 `observed_workflows`／`missing_workflows`（寫入 `candidate_full_ci_partial_run_observed`）；逾時仍缺時進入終態 `unobserved_timeout`（`partial_timeout: true`、`recovery_skipped_reason: "already_started_workflows_present"`，並分列歷史 `observed_workflows` 與當輪 `currently_observed_workflows`）及寫入明確 `last_error` 與 `candidate_full_ci_trigger_unobserved`。合併門檻仍嚴格依當輪完整成功判定，歷史 `observed_workflows` 不得用於放行合併。
  - `state = "run_observed"`：僅當**所有**必要 workflow 皆已出現（`missing_workflows == []`）後才進入終態，寫入 `candidate_full_ci_run_observed`，後續不再觸發。
  - `state = "reused_existing"`：若同一 `candidate_sha` 已有完整通過結果（例如現行流程或手動預先觸發），直接沿用，不再加標籤。
  - `state = "unobserved_timeout"`：全部逾時（超過 `max_unobserved_retries`）或部分逾時（已有 workflow 啟動而略過重送）時進入終態並寫入 `last_error` 與 `candidate_full_ci_trigger_unobserved`。若 `reconcile_candidate_lifecycle` 觀察到無必要 workflow 仍在執行且仍有必要 workflow 缺失，會將 `ci_status` 收斂為 `failure` 並附上逾時訊息退回 owner，避免任務永久停在 `queued`。
  - `state = "retry_pending"`：變更前唯讀查詢失敗或設定錯誤時記錄 `attempts`、`last_attempt_at`、`next_retry_at`、`last_error` 並寫入 `candidate_full_ci_trigger_failed`（含 `state`、`outcome`、`operation_key`）；退避時間依 `retry_backoff_seconds`（預設 `[30, 60, 120, 300]` 秒）重試。
- **已結束但無法通過的必要流程或工作有界收斂（`_reconcile_unpassable_full_ci`）**：
  - `evaluate_full_ci_gate` 會以 `has_unpassable_required_workflow` 標示必要 workflow 的 `skipped`（`SKIPPED`／`NEUTRAL` 結論，或 `job_skipped_or_neutral` 非 `SUCCESS` 工作）、`incomplete`（其他非 `SUCCESS` 結論，如空結論）與 `missing_jobs`（`missing_required_jobs`）。
  - `reconcile_candidate_lifecycle` 涵蓋初次觀察與觸發後兩種情境（並由 `save_bus_state` 持久化 `full_ci_unpassable` 跨重啟保留），在 `unpassable_result_timeout_seconds`（預設 `60` 秒）緩衝期內維持 `queued` 並記錄 `candidate_full_ci_unpassable_observed`，保留資料延遲後補齊（轉 `success`）、仍在跑（轉 `running`）及瞬時查詢失敗（不清除／重設期限）等正常情境。
  - 期限屆滿仍無法通過時，寫入 `candidate_full_ci_unpassable_failed` 並將 `CANDIDATE_CI_STATUS` 收斂為 `failure`，訊息載明 workflow 名稱、`run_id` 與具體原因（缺失工作／非 `SUCCESS` 工作／結束結論），將已核准任務退回 owner（`in_progress`）且不會觸發自動恢復。
- 瞬時 `candidate_pr_observation` 或 `lookup_failed` 錯誤不會覆寫既有 `triggered`／`dispatching` 狀態，確保下一輪能正常查核收斂。
- 若 `ci-full` 標籤尚未存在，`_add_full_ci_label` 會自動執行 `gh label create` 並重試一次（不走 `_LABELS_UNAVAILABLE` 靜默降級）。

## 3. 相容性與流程配合

- 本卡合併時，`.github/workflows/repository-validation.yml` 與 `.github/workflows/workbench-browser.yml` 仍維持 PR 更新即跑完整檢查。
- 核准後派工器偵測到同一 SHA 已有完整 `SUCCESS` 結果時，直接記錄 `candidate_full_ci_reused` 並沿用，不會額外觸發重複執行；完整檢查進行中時也不會重複觸發。
- 交審（`handoff`）與核准（`approve`）皆不需等待完整檢查；核准後完整檢查失敗時，任務退回 `in_progress` 交給 owner 修正並推送新 SHA 重新交審。
- 核准後若推送新版本：PR head drift 不會合併也不會觸發；重新 `handoff` 會清除 `reviewed_sha`、`ci_sha`、`ci_status` 與 `ci_run_url`，舊核准與舊完整檢查無法用於新版本。

## 4. 限制：未綁定看板卡的 PR

未綁定 `ai-status.json` 看板任務卡的 PR **不會經過派工器**，且目前 `dev` 沒有分支保護。因此這類 PR 合併前**必須手動對該 PR 與 `dev` 的合併結果執行完整檢查，並確認所有必要工作皆為 `SUCCESS`**，不得只憑快速檢查手動合併。

## 4.5 實機探測與相容性紀錄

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
| Codex Finding 2（`1141a9f1`）：必要流程或工作已結束但缺漏、略過、neutral 或空結論時永久停在 `queued` | `tools/development-orchestrator/github_bus.py` (`DEFAULT_FULL_CI_GATE`, `_UNPASSABLE_COMPLETED_WORKFLOW_STATUSES`, `full_ci_gate_settings`, `save_bus_state`, `_full_ci_gate_signature`, `evaluate_full_ci_gate`, `_reconcile_unpassable_full_ci`, `reconcile_candidate_lifecycle`)、`config/config.example.json`、`test_github_bus.py` (`test_unpassable_completed_workflow_or_jobs_converge_to_failure_with_reason`, `test_unpassable_settle_window_preserves_delayed_backfill_running_and_success`) | `1141a9f1` probe：`F2 missing_jobs/skipped_job/neutral_workflow: trigger_state=run_observed statuses=['queued', 'queued'] gh_calls=0` → 修正版：三者皆 `trigger_state=run_observed statuses=['queued', 'failure'] gh_calls=0`，明確訊息載明 `Repository validation (run 101)` 與缺失工作／非 `SUCCESS` 工作／`NEUTRAL` 結論；涵蓋初次觀察與觸發後、跨重啟持久化 `full_ci_unpassable`、端到端退回 `in_progress`（`awaiting_ci_recovery=False`）、資料延遲補齊轉 `success` 合併、轉 `running`、第二流程仍在跑不誤殺及瞬時查詢失敗不重設期限 | 同上 `Ran 32 tests - OK` (exit 0)；全套 `Ran 1401 tests - OK` (exit 0)；`control_plane/tests` `Ran 115 tests - OK` (exit 0) | 僅模擬 GitHub API、時鐘與狀態持久化；緩衝秒數預設 `60` 秒 |
| 只過快速檢查／沒觸發／略過／neutral／取消／缺工作／版本或事件或 PR 不符／查詢失敗都不會合併 | `tools/development-orchestrator/github_bus.py` (`evaluate_full_ci_gate`, `reconcile_candidate_lifecycle`, `request_candidate_auto_merge`)、`tools/development-orchestrator/test_github_bus.py` (`FullCiGateAndTriggerTests`) | 舊版（`42bd8fa5`）：`FAILED (failures=19, errors=2)` (exit 1) → 修正版：32/32 通過 (exit 0) | `env PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=tools/development-orchestrator python3 -B -m unittest test_github_bus.FullCiGateAndTriggerTests -v` (exit 0) | 無 |
| 核准後同一 SHA 只觸發一次、重啟不重複、沿用既有成功、失敗退避重試與紀錄 | `tools/development-orchestrator/github_bus.py` (`trigger_candidate_full_ci`, `save_bus_state`, `_record_full_ci_trigger_retry`)、`test_github_bus.py` | 含重啟重載、耐久意圖、回應遺失收斂、stale label 移除重加、缺 label 建立、失敗退避重試、`candidate_full_ci_reused`、run 延遲／逾時恢復、逐流程部分觀察（含暫時回傳空清單保留歷史不重送）與逾時不重跑已啟動者及已核准失敗後不自動恢復測試全數通過 | `env PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=tools/development-orchestrator python3 -B -m unittest discover -s tools/development-orchestrator -p 'test_*.py' -q` → `Ran 1401 tests - OK` (exit 0) | 實機 workflow 的 `labeled` 觸發由後續 `CI-FAST-THEN-FULL-20261227` 驗證 |
| 核准後推新版本使核准與舊完整檢查失效 | `tools/development-orchestrator/test_github_bus.py` (`test_full_lifecycle_repush_invalidates_old_approval_and_full_ci`, `test_approved_candidate_ci_failure_is_not_auto_recovered`)、`test_ai_status.py` (`test_new_handoff_or_head_drift_after_approval_invalidates_review_and_full_ci`) | 完整流程驗證 v1 核准後推 v2 阻擋合併與觸發、重新 handoff 清除 `reviewed_sha`/`ci_*`、舊 SHA run 被拒並重觸發 v2；已核准失敗候選（`reviewed_sha` 已設）確認 `awaiting_ci_recovery` 為 `False` 且不會被自動恢復；通過 | 同上 `Ran 1401 tests - OK` (exit 0) | 無 |
| 交審與核准不需等待完整檢查且規則與提示一致 | `tools/development-orchestrator/templates/wakeup.txt`, `templates/github_review_pr.md`, `AI_COLLABORATION_GUIDE.md`, `SUPERVISOR_OPERATING_MODEL.md`, `test_ai_status.py`, `test_supervisor.py` | `handoff`/`approve` 在無 CI/`queued`/`running` 狀態皆成功；`review_ready_dispatch` 不等待 `ci_status`；prompt 文案一致性測試與 `validate_repository.py` 通過 | `Ran 1401 tests - OK`、`Ran 115 tests - OK`、`python3 scripts/validate_repository.py`（12 原檔、1576 連結、5 JS，exit 0）、`python3 scripts/check_secret_hygiene.py`（exit 0） | 無 |
| 與現行流程相容並附實際執行紀錄 | §4.5 實機紀錄：PR #543 `evaluate_full_ci_gate` + HTTP 403 fail-closed + `ci-full` label 不重複觸發、PR #542 合成 `OPEN` 相容探測（run `51976847574` / `51976847579`） | 實機探測全部符合預期：`not_required` 明確記錄、HTTP 403 fail-closed、PR #542 5/5 通過、`ci-full` label 未重複觸發；另註記已合併歷史 PR #542 run `51976847574` 的 `pull_requests` 為空陣列，本修正對開放 PR 採 fail-closed 要求 `pull_requests[*].base.ref`（PR #543 run `51984440399`／`51985817639`／`51987285125` 實測皆有） | 見 §4.5 | `dev` 尚未啟用分支保護（已知限制）；最終 candidate SHA 的 hosted `Repository validation` 交審時為 pending，由 GitHub bus 收錄 |
| 派工器既有測試全數通過且未放寬斷言 | `test_github_bus.py`（同步 `view_argv`／`_try_auto_merge`／`test_renamed_file_from_workbench_path_requires_workbench_browser`／`test_full_lifecycle_repush_invalidates_old_approval_and_full_ci` 的 `changedFiles` 契約並新增 4 項 `9f52926c` 與 3 項 `1141a9f1` 退修回歸）、`test_supervisor.py`（補齊 `pull_requests[*].base.ref: "dev"`，斷言未放寬） | 全套 orchestrator + control-plane 通過 | `Ran 1401 tests - OK` (exit 0)；`control_plane/tests`: `Ran 115 tests - OK` (exit 0) | 無 |
| 由不同模型家族對同一 SHA 獨立審查且完整 CI 通過 | Owner: `Antigravity`；Reviewer: `Codex` | 交接給 `Codex` 獨立複審；最終 candidate SHA 的 hosted CI pending，依規則交審不等待完整檢查 | PR #543 | 待 `Codex` 審查與 GitHub bus 收錄最終 SHA 完整 CI |
