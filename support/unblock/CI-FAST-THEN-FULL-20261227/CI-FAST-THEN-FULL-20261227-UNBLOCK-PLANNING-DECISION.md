# CI-FAST-THEN-FULL-20261227 規劃決議：`run-name` 契約衝突與雙卡循環死鎖解卡順序

- **日期**：`2026-12-28`
- **任務**：`CI-FAST-THEN-FULL-20261227-UNBLOCK-PLANNING-DECISION`
- **原決議（`e2d8a470`）**：Owner `Antigravity`｜Reviewer `Codex2`
- **本輪修訂（2026-12-29）**：Owner `Claude`｜Reviewer `Codex`，沿 [PR #590](https://github.com/ajoe734/travel-ai-platform/pull/590) 原分支續作。底稿為 Supervisor 工作樹（基準 `8817d0f51423e85b2d7dee305d22cb49b625bc70`）內未提交的同名檔，blob `2f9a3d33b85b4d4b7901ea7a491d6a29e2ca0b73`。`Codex2` 對 `e2d8a470` 的核准不適用於修訂後版本。
- **核對基線 `origin/dev`**：`7c4303f98e0927f2c5c78de315c23c4196b2bc0a`
- **現役派工器 release**：`orchestrator-54087340f601480fe1e0bd5281659d4779786e4e`（PID `2848141`，`~/.local/state/development-supervisor/runtime-release.json` 顯示 `loaded: "54087340f601480fe1e0bd5281659d4779786e4e"`、`advancing: true`）
- **父卡**：`CI-FAST-THEN-FULL-20261227`（Owner `Codex2`、Reviewer `Antigravity`、[PR #577](https://github.com/ajoe734/travel-ai-platform/pull/577)，head `8856ec099fb550c166287fc7579218c9baa8e925`，`status: blocked`）
- **既有診斷紀錄**：[CI-FAST-THEN-FULL-20261227-UNBLOCK-MANUAL-UNBLOCK.md](CI-FAST-THEN-FULL-20261227-UNBLOCK-MANUAL-UNBLOCK.md)

> **本文件性質**：純規劃決議與範圍切分（Scope Cut）文件。本 worker 未修改任何產品碼、workflow、選案器或派工器，亦未跨卡改寫父卡或其他任務的機器狀態。

---

## 1. 決議摘要（Executive Summary）

### 核心發現：雙卡循環死鎖＋主幹 `dev` 紅燈

1. **契約衝突（非 workflow 設計錯誤，須由派工器修正）**
   - 保留 `.github/workflows/repository-validation.yml` 與 `.github/workflows/workbench-browser.yml` 的 `run-name:` 契約（`pr-fast <sha>`、`pr-full <sha>`、`pr-label-only <sha>`）；此契約早由 `DEV-FIX-B17E177D35897F24`（PR #563 / `5c6a52217298b286666e2f057cb30788bb0873c5`）確立。
   - 根因是現役 release `54087340`（與 `origin/dev` `7c4303f9` 程式碼完全相同）之 `tools/development-orchestrator/github_bus.py` 的 `_non_full_run`（L1096–1105）與 `_workflow_matches_spec`（L1350–1361）誤假設 GitHub REST API 會保留靜態 `run["name"] == workflow name`。
   - 實測 GitHub `/actions/runs` 在 workflow 設定 `run-name:` 後，會將 `.name` 與 `.display_title` 同時覆寫為 `run-name` 值，僅 `.path` 保留穩定的 workflow 路徑。

2. **既有派工器修正卡已存在，不另開重複卡**
   - `DEV-FIX-9ED733FCA047F00E`（[PR #586](https://github.com/ajoe734/travel-ai-platform/pull/586)）持有 `tools/development-orchestrator/` 與 `tests/ci/test_ci_select_tests.py` 的 `write_scopes`。原決議核對的 head 為 `eb121ea7cbfb4e90e7144ba6c989f677e37300cf`，現行 head 為 `bae932c221afdf9e2914bbc92300d45aaea28e74`（§3.5）。
   - 唯讀核對其 `tools/development-orchestrator/github_bus.py` 補丁，確認**已實作** `_non_full_run` 與 `_workflow_matches_spec` 對 `pr-full / pr-fast / pr-label-only <head_sha>` 搭配 `path` 精確核對的相容修正。
   - 因此**不得**另開與 PR #586 重疊的 `github_bus.py` 修正卡。

3. **雙卡循環死鎖**
   - #577 需先取得可辨識動態名稱的派工器，#586 則需要 `dev` 上的選案測試修正，而該修正原本只在 #577。
   - 由 #586 同時承接相容修正與選案測試，兩個 PR 不再互相等待。

### 交付決議

1. 保留 #577 的 `run-name` 契約，辨識修正由 #586 承接。
2. 選案測試的三項斷言修正也由 #586 承接，不另開單檔前置卡。這取代 `e2d8a470` 原先切出前置卡的做法。
3. 順序為 #586 合併 → 派工器換版 → #577 同步並重新交審（§4）。#589 記錄的「先合併 #577」不再適用。
4. 父卡在換版完成前維持 `blocked`，本卡不改父卡的相依、範圍或驗收項目。

## 2. 設計方案取捨（為何保留 `run-name` 並於派工器修正）

| 評估面向 | 方案 A（採納）：保留 `run-name:`，於 `github_bus.py` 修正並換版 | 方案 B（否決）：移除兩份 workflow 的 `run-name:` 以遷就現役 `54087340` |
| --- | --- | --- |
| 與既有契約一致性 | 符合 `DEV-FIX-B17E177D35897F24`（`5c6a5221`）已確立的 `pr-fast` / `pr-full` / `pr-label-only <head_sha>` 契約 | 破壞既有 run 分類契約 |
| 非完整執行隔離（`_non_full_run`） | 搭配 `path` 精確核對與 `<kind> <head_sha>` 完整比對，可正確區分快速檢查、無關標籤與完整檢查 | 移除 `run-name:` 後 GitHub 將 `display_title` 設為 commit 訊息而非 `pr-fast <sha>` / `pr-label-only <sha>`，`_non_full_run` 仍永遠回傳 `""` |
| 無關標籤誤傷風險 | 無關標籤（如 `travel-review`）觸發的 `pr-label-only` 執行不會覆蓋有效 `pr-full` | 略過執行會與 `pr-full` 共享同一 `_run_context` 與 `matching_runs`，覆蓋有效 `pr-full` 結果或於 60 秒後觸發 `_reconcile_unpassable_full_ci` 誤退修 |
| 舊版取消邏輯（`cancel-stale-full`） | 持續以 `.path` + `.display_title \| startswith("pr-full ")` 精確取消舊 head 的完整 run，不誤傷 `pr-fast` 或同 SHA 執行 | 失去辨識 `pr-full` 的標記，無法區分快速與完整執行 |
| 範圍與執行成本 | `DEV-FIX-9ED733FCA047F00E`（PR #586）已實作相容邏輯且無 `write_scopes` 衝突，無須重寫 workflow | 無法解決上述分類缺陷且仍需改動派工器 |

---

## 3. 實測現況與唯讀證據

§3.1–§3.4 為原決議於 2026-12-28 的紀錄，§3.5–§3.6 為 2026-12-29 的更新。

以下 PR 相關 hosted 執行皆明確區分「PR 合併結果」（含 `PR head SHA` 與 `實際檢出 SHA`）與 `dev` direct push 執行，遵守 `AI_COLLABORATION_GUIDE.md` §5。

### 3.1 現役派工器與 `origin/dev` 一致性

- `.artifacts/releases/active` 指向 `/home/hsinping_hung_cctech_support_com/workspace/travel-ai-platform/.artifacts/releases/orchestrator-54087340f601480fe1e0bd5281659d4779786e4e`。
- `~/.local/state/development-supervisor/runtime-release.json`：`pid: 2848141`、`loaded: "54087340f601480fe1e0bd5281659d4779786e4e"`、`advancing: true`。
- `diff -u` 比對現役 release `54087340` 與 `origin/dev`（`7c4303f9`）之 `tools/development-orchestrator/github_bus.py` 輸出為空（兩者完全相同）。

### 3.2 現役 `54087340` `github_bus.py` 對 PR #577 即時 API 回應之唯讀探測

直接載入現役 release `54087340` 之 `github_bus.py`，呼叫 `_workflow_matches_spec` 與 `_non_full_run` 對 live `/actions/runs?head_sha=...` 測試：

| 目標 PR #577 head SHA | 查詢 run 數 | `matched_spec` | `non_full` | API 實測欄位樣本 |
| --- | --- | --- | --- | --- |
| `a0077f0ef7e720a18dd36047f820ef48e8541c3a`（含已 `success` 的 `pr-full` run `52162989493` 與 `52162989438`） | `10` | `[]` | `[]` | `.name == .display_title == "pr-full a0077f0ef7e720a18dd36047f820ef48e8541c3a"`；`.path` 為 `.github/workflows/repository-validation.yml` / `.github/workflows/workbench-browser.yml` |
| `8856ec099fb550c166287fc7579218c9baa8e925`（現行 PR #577 head；run `52183484069` `pr-fast`、`52183484056` `pr-label-only`） | `2` | `[]` | `[]` | `.name == .display_title == "pr-fast 8856ec09..."` / `"pr-label-only 8856ec09..."`；`.path` 分別為兩份 workflow 路徑 |

### 3.3 PR #577 現行候選 `8856ec099fb550c166287fc7579218c9baa8e925` 快速執行最新狀態

補齊父卡 `next` 於 `2026-12-27T23:05Z` 仍記錄為 `IN_PROGRESS` 後的終態：

- **`Repository validation` run `52183484069`**（`event: "pull_request"`，**PR 合併結果**，非直接檢出 head；`PR head SHA: 8856ec099fb550c166287fc7579218c9baa8e925`；`實際檢出 SHA: 5e7bb1cdd922ace7174267b9efc30b68a84ac99d`，來源 job `161368421552` 日誌 `Show event, checked-out SHA and PR head SHA`）：
  - 已於 `2026-12-27T23:06:58Z` 完成（`status: COMPLETED`、`conclusion: SUCCESS`）。
  - Jobs：`cancel-stale-full` `SUCCESS`、`validate-fast` `SUCCESS`、`db-migration-lifecycle` `SKIPPED`、`db-repository-tests` `SKIPPED`。
- **`Workbench browser` run `52183484056`**（`event: "pull_request"`，**PR 合併結果**；`PR head SHA: 8856ec099fb550c166287fc7579218c9baa8e925`；`cancel-stale-full` job `161366207261` 未執行 checkout 故無實際檢出 SHA）：
  - 已於 `2026-12-27T22:48:33Z` 完成（`status: COMPLETED`、`conclusion: SUCCESS`）。
  - Jobs：`cancel-stale-full` `SUCCESS`、`workbench-browser` `SKIPPED`、`workbench-api-browser` `SKIPPED`。
- **判定警示**：上述僅代表 `8856ec09` 的快速檢查與 `cancel-stale-full` 已結束，**絕不**代表完整檢查通過或可交審合併。

### 3.4 PR #586 舊 head `eb121ea7cbfb4e90e7144ba6c989f677e37300cf` 核對（已由 §3.5 更新）

- **已含 `run-name` 相容修正**：唯讀檢視 PR #586 的 `tools/development-orchestrator/github_bus.py` 補丁：
  - `_non_full_run`（L1096–1124，補丁 hunk L1098 起）：已接受 `run["name"] == f"{kind} {head_sha}"`（配合設定 `path` 核對），同時保留舊版靜態 `name` + `display_title` 格式。
  - `_workflow_matches_spec`（L1409–1433，動態 `run-name` 分支 L1418–1433）：在 `expected_path` 命中前提下，除靜態 `expected_name` 外亦接受 `event == "pull_request"` 的 `pr-full / pr-fast / pr-label-only <head_sha>`。
- **失敗原因為 `dev` 基線紅燈**：
  - [run 52171938542](https://github.com/ajoe734/travel-ai-platform/actions/runs/52171938542)（`event: "pull_request"`，**PR 合併結果**；`PR head SHA: eb121ea7cbfb4e90e7144ba6c989f677e37300cf`；`實際檢出 SHA: de4de0102927c06ac48350549bb4ade6ec076beb`，來源 job `161328869595` 日誌，引自 PR #589 查證紀錄）與 `dev` direct-push [run 52115917462](https://github.com/ajoe734/travel-ai-platform/actions/runs/52115917462)（直接檢出 `7c4303f98e0927f2c5c78de315c23c4196b2bc0a`）皆因 `tests/ci/test_ci_select_tests.py::test_selection_on_the_current_repository` 3 項斷言失敗。
  - 根因：`f1ac4169`（PR #572）變更 `services/application/__main__.py:197` 使 `tests/voice_evidence_test.py` 被保守選入；而 PR #546（`7c4303f9`）沿用舊綠燈基線合併。該 head 僅改動 `tools/development-orchestrator/github_bus.py` 與 `tools/development-orchestrator/test_github_bus.py`。

### 3.5 PR #586 現行 head `bae932c221afdf9e2914bbc92300d45aaea28e74` 核對

- **看板狀態**：`DEV-FIX-9ED733FCA047F00E` 為 `review`（Owner `Codex`、Reviewer `Claude`），尚未核准或合併。`origin/dev` 仍為 `7c4303f9`，現役 release 仍為 `54087340`。
- **完整 CI**：[run 52372944278](https://github.com/ajoe734/travel-ai-platform/actions/runs/52372944278) attempt 1 為 PR 合併結果，實際檢出 SHA `2d57ea25c6a7a75021f70521ce8ca70327131b42`，PR head SHA `bae932c2`。`validate`（8623 passed）、`db-migration-lifecycle`、`db-repository-tests` 皆 `SUCCESS`。
- **選案測試**：`tests/ci/test_ci_select_tests.py` 與 #577 的 `8856ec09` 逐字相同，`test_selection_on_the_current_repository` 六例在上述 run 全數通過。
- **辨識結果**：以兩版 `github_bus.py` 讀取 #577 的實際 runs，欄位為可辨識筆數。

| #577 head | run 數 | 現役 `54087340` | `bae932c2` |
| --- | --- | --- | --- |
| `a0077f0e` | 10 | 0 | 10（`pr-full` 4、`pr-fast` 1、`pr-label-only` 5） |
| `8856ec09` | 2 | 0 | 2（`pr-fast` 1、`pr-label-only` 1） |

  把 `pr-full` 樣本的路徑或名稱中的 SHA 改錯後，`bae932c2` 的 `_workflow_matches_spec` 皆回傳 `False`。
- **合併試算**：`git merge-tree` 顯示 #586 與 #577、#590 均無衝突。#577 併入 #586 後，選案測試不再有差異，只剩兩份 workflow、`tests/ci/test_ci_fast_then_full_workflows.py` 與 `AI_COLLABORATION_GUIDE.md`。

### 3.6 PR #590 舊 head `e2d8a470` 的完整 CI 失敗

[run 52187832067](https://github.com/ajoe734/travel-ai-platform/actions/runs/52187832067) attempt 1 為 PR 合併結果，實際檢出 SHA `7dc60fb58b1aca71db5f22ffecd717a076b0666b`。兩個 DB 工作通過，`validate`（job `161380273928`）為 3 failed、8620 passed。

- **首個失敗**：`test_selection_on_the_current_repository` 的 `services/billing/export.py` 案例，`tests/ci/test_ci_select_tests.py:1624` 的 `assert not any(path.startswith(excluded) for path in selected)` 得到 `assert not True`。被排除的 `tests/voice_evidence_test.py` 實際上被選入。
- **另外兩例**：`tools/development-orchestrator/common.py` 與 `AGENTS.md`，斷言與原因相同。
- **本機重現**：在 `7c4303f9` 只跑這六例，結果為 3 failed、3 passed，失敗案例相同。

本 PR 只改決議文件，這三項失敗來自 `dev`。#586 合併前，本 PR 的完整 CI 仍會重現同樣的失敗。

## 4. 交付與接回順序

| 步驟 | 執行者 | 動作 | 完成條件 |
| --- | --- | --- | --- |
| 1 | #586 的 Reviewer 與派工器 | 對 `bae932c2` 獨立審查並合併 | `dev` 含 #586 的 merge SHA，且該次 push 的 `Repository validation` 成功 |
| 2 | Supervisor | 依原生流程換版 | `runtime-release.json` 的 `loaded` 包含該 merge SHA，PID 為單一行程且 `advancing: true` |
| 3 | 本卡 Owner | #590 正常合併 `origin/dev`，重跑文件檢查並交審 | 新 SHA 取得獨立審查與完整 CI |
| 4 | #577 的 Owner | 在 `codex2/ci-fast-then-full-20261227` 正常合併 `origin/dev`，更新證據表後重新交審 | 差異只剩 §3.5 所列四檔，新 SHA 依序取得快速檢查、獨立審查與單次完整 CI |

- 步驟 3 只需等步驟 1。步驟 4 須等步驟 1、2 都完成，父卡才由 Supervisor 解除 `blocked`。
- 已推送的分支一律用一般合併與推送，不 rebase 或 force push。
- `Codex` 審查本卡前，須先通過原生的作者與草稿參與資格查核。若有衝突，保留候選並交回換審。
- 本卡結案前，再比對父卡的 `status`、`waiting_for`、`next` 與本卡保存的三個 `resolved_parent_*` 欄位。若父卡已變動，先由原生流程重核，以免寫回舊值。

## 5. 驗收與證據對照表

| 驗收項 | 依據 | 舊版 → 修正版結果 | 命令與證據 | 未驗項與限制 |
| --- | --- | --- | --- | --- |
| Resolve or route the missing product/contract decision through canonical planning artifacts | §1、§2；`github_bus.py` 的 `_non_full_run`、`_workflow_matches_spec` | #577 的 12 筆 runs：`54087340` 辨識 0 筆 → `bae932c2` 辨識 12 筆 | §3.5 唯讀 probe | #586 尚未核准、合併，派工器尚未換版 |
| Record the decision, scope cut, or explicit follow-up needed by the parent task | §1 交付決議、§4 | 選案六例：`7c4303f9` 3 failed、3 passed → `bae932c2` 6 passed | 本機 `python3 -m pytest tests/ci/test_ci_select_tests.py -k test_selection_on_the_current_repository`（exit 1，符合預期）；run `52187832067`、`52372944278` | 無 |
| Produce task-scoped commit/push/PR evidence for any canonical change | 只改本檔，PR #590 | 純文件，不適用 | `validate_repository.py`、`check_secret_hygiene.py`、`git diff --check`；提交 SHA 見看板紀錄 | 新 SHA 的完整 CI 與獨立審查待步驟 1 完成後取得 |
| Update the parent task with the concrete unblocked next step | §4 步驟 4；看板 `resolved_parent_*` | 不適用 | 2026-12-29 比對三欄與父卡一致，未改寫父卡 | 結案前須再比對一次 |
