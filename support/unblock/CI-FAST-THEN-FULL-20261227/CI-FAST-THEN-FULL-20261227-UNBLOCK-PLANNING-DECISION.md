# CI-FAST-THEN-FULL-20261227 規劃決議：`run-name` 契約衝突與雙卡循環死鎖解卡順序

- **日期**：`2026-12-28`
- **任務**：`CI-FAST-THEN-FULL-20261227-UNBLOCK-PLANNING-DECISION`
- **Owner**：`Antigravity`｜**Reviewer**：`Codex2`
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
   - `DEV-FIX-9ED733FCA047F00E`（[PR #586](https://github.com/ajoe734/travel-ai-platform/pull/586)，head `eb121ea7cbfb4e90e7144ba6c989f677e37300cf`，目前 `status: blocked`）已持有 `tools/development-orchestrator/` 全部 217 檔的 `write_scopes`。
   - 唯讀核對 PR #586 的 `tools/development-orchestrator/github_bus.py` 補丁，確認其**已實作** `_non_full_run`（L1096–1124）與 `_workflow_matches_spec`（L1409–1433，動態 `run-name` 分支 L1418–1433）對 `pr-full / pr-fast / pr-label-only <head_sha>` 搭配 `path` 精確核對的相容修正。
   - 因此**不得**另開與 PR #586 重疊的 `github_bus.py` 修正卡。

3. **雙卡循環死鎖**
   - `CI-FAST-THEN-FULL-20261227`（PR #577）在 `DEV-FIX-9ED733FCA047F00E`（PR #586）合併並完成現役 release 換版前，**不可**交審或合併，否則現役派工器無法辨識 `pr-full` 並會導致全 repo 自動合併失效。
   - `DEV-FIX-9ED733FCA047F00E`（PR #586）與全 repo 所有基於 `origin/dev` `7c4303f9` 的 PR（含本解阻卡及 PR #584、#588、#589、#568）皆被 `origin/dev` `7c4303f9` 既有的 `tests/ci/test_ci_select_tests.py` 3 項斷言回歸擋住（`dev` direct-push run `52115917462` 失敗；PR #572 `f1ac4169` 改動 `services/application/__main__.py:197` 後，PR #546 `7c4303f9` 沿用舊綠燈合併）。
   - 該 3 項斷言修正目前被綁在 PR #577（`CI-FAST-THEN-FULL-20261227`）內，且 `DEV-FIX-9ED733FCA047F00E-UNBLOCK-MANUAL-UNBLOCK`（[PR #589](https://github.com/ajoe734/travel-ai-platform/pull/589)）原建議等 PR #577 先合併——形成「PR #577 等 PR #586 換版 ↔ PR #586 等 PR #577 修 `dev` 紅燈」的雙向死鎖。

### 四項正式規劃決定

1. **保留 `run-name` 契約，由 `DEV-FIX-9ED733FCA047F00E`（PR #586）承接派工器相容修正**；不退回無 `run-name` 設計（詳見 §2 方案比較），亦不另開與 PR #586 衝突的派工器修正卡。
2. **範圍切分（Scope Cut）破除死鎖**：將 `tests/ci/test_ci_select_tests.py` 的 3 項 `test_selection_on_the_current_repository` 斷言修正從 `CI-FAST-THEN-FULL-20261227` 拆出為單檔前置卡 `CI-SELECT-TESTS-DEV-FIX-20261228`（`write_scopes: ["tests/ci/test_ci_select_tests.py"]`，`depends_on: []`），並將 `CI-FAST-THEN-FULL-20261227` 的 `write_scopes` 中 `"tests/ci/"` 縮窄為 `"tests/ci/test_ci_fast_then_full_workflows.py"`。
3. **明確無環相依順序（Acyclic DAG）**：
   `CI-SELECT-TESTS-DEV-FIX-20261228` → `DEV-FIX-9ED733FCA047F00E`（合併＋現役 release 換版）→ `CI-FAST-THEN-FULL-20261227`（PR #577 同步 `origin/dev` 後重走快速檢查→審查→核准→單次 `ci-full` 完整檢查→自動合併）。
4. **父卡維持 `blocked` 直至前三步完成，並記錄自舉限制**：
   - 合併本解阻卡時，父卡 `CI-FAST-THEN-FULL-20261227` 必須維持 `status=blocked`（須顯式設定 `PARENT_STATUS=blocked`／`resolved_parent_status=blocked`，避免 `transition_after_merge` 預設轉為 `todo`）。
   - **自舉限制**：本解阻卡自身交審核准後的 hosted `Repository validation` 亦會受 `origin/dev` `7c4303f9` 既有 3 項紅燈影響；Supervisor 應**無須等本 PR 自動合併**即可依 §4 Action 1 建立並優先完成 `CI-SELECT-TESTS-DEV-FIX-20261228` 以恢復 `dev` 綠燈，隨後本卡與 PR #586 等 PR 即可順利通過完整 CI 並依序合併。

---

## 2. 設計方案取捨（為何保留 `run-name` 並於派工器修正）

| 評估面向 | 方案 A（採納）：保留 `run-name:`，於 `github_bus.py` 修正並換版 | 方案 B（否決）：移除兩份 workflow 的 `run-name:` 以遷就現役 `54087340` |
| --- | --- | --- |
| 與既有契約一致性 | 符合 `DEV-FIX-B17E177D35897F24`（`5c6a5221`）已確立的 `pr-fast` / `pr-full` / `pr-label-only <head_sha>` 契約 | 破壞既有 run 分類契約 |
| 非完整執行隔離（`_non_full_run`） | 搭配 `path` 精確核對與 `<kind> <head_sha>` 完整比對，可正確區分快速檢查、無關標籤與完整檢查 | 移除 `run-name:` 後 GitHub 將 `display_title` 設為 commit 訊息而非 `pr-fast <sha>` / `pr-label-only <sha>`，`_non_full_run` 仍永遠回傳 `""` |
| 無關標籤誤傷風險 | 無關標籤（如 `travel-review`）觸發的 `pr-label-only` 執行不會覆蓋有效 `pr-full` | 略過執行會與 `pr-full` 共享同一 `_run_context` 與 `matching_runs`，覆蓋有效 `pr-full` 結果或於 60 秒後觸發 `_reconcile_unpassable_full_ci` 誤退修 |
| 舊版取消邏輯（`cancel-stale-full`） | 持續以 `.path` + `.display_title \| startswith("pr-full ")` 精確取消舊 head 的完整 run，不誤傷 `pr-fast` 或同 SHA 執行 | 失去辨識 `pr-full` 的標記，無法區分快速與完整執行 |
| 範圍與執行成本 | `DEV-FIX-9ED733FCA047F00E`（PR #586）已實作相容邏輯且無 `write_scopes` 衝突，無須重寫 workflow | 無法解決上述分類缺陷且仍需改動派工器 |

---

## 3. 實測現況與唯讀證據（2026-12-28）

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

### 3.4 PR #586（`DEV-FIX-9ED733FCA047F00E`，head `eb121ea7cbfb4e90e7144ba6c989f677e37300cf`）核對

- **已含 `run-name` 相容修正**：唯讀檢視 PR #586 的 `tools/development-orchestrator/github_bus.py` 補丁：
  - `_non_full_run`（L1096–1124，補丁 hunk L1098 起）：已接受 `run["name"] == f"{kind} {head_sha}"`（配合設定 `path` 核對），同時保留舊版靜態 `name` + `display_title` 格式。
  - `_workflow_matches_spec`（L1409–1433，動態 `run-name` 分支 L1418–1433）：在 `expected_path` 命中前提下，除靜態 `expected_name` 外亦接受 `event == "pull_request"` 的 `pr-full / pr-fast / pr-label-only <head_sha>`。
- **失敗原因為 `dev` 基線紅燈**：
  - [run 52171938542](https://github.com/ajoe734/travel-ai-platform/actions/runs/52171938542)（`event: "pull_request"`，**PR 合併結果**；`PR head SHA: eb121ea7cbfb4e90e7144ba6c989f677e37300cf`；`實際檢出 SHA: de4de0102927c06ac48350549bb4ade6ec076beb`，來源 job `161328869595` 日誌，引自 PR #589 查證紀錄）與 `dev` direct-push [run 52115917462](https://github.com/ajoe734/travel-ai-platform/actions/runs/52115917462)（直接檢出 `7c4303f98e0927f2c5c78de315c23c4196b2bc0a`）皆因 `tests/ci/test_ci_select_tests.py::test_selection_on_the_current_repository` 3 項斷言失敗。
  - 根因：`f1ac4169`（PR #572）變更 `services/application/__main__.py:197` 使 `tests/voice_evidence_test.py` 被保守選入；而 PR #546（`7c4303f9`）沿用舊綠燈基線合併。PR #586 僅改動 `tools/development-orchestrator/github_bus.py` 與 `tools/development-orchestrator/test_github_bus.py`。

### 3.5 全看板未結案 `write_scopes` 重疊核對

唯讀檢查 `ai-status.json` 全體非 `done` 任務：

- `tests/ci/test_ci_select_tests.py`、`tests/ci/test_ci_fast_then_full_workflows.py`：僅 `CI-FAST-THEN-FULL-20261227`（`blocked`）持有 `tests/ci/`。
- `tools/development-orchestrator/github_bus.py`、`tools/development-orchestrator/test_github_bus.py`：僅 `DEV-FIX-9ED733FCA047F00E`（`blocked`）持有（共 217 檔）。
- 無其他未結案任務與上述四個檔案重疊。

---

## 4. 解卡順序與 Supervisor 執行動作

> **權限邊界**：受派 worker 無法跨卡修改狀態或執行 `assign`（`ai_status.py` 會拒絕跨卡寫入）。以下 `Action 0`–`Action 4` 全數由 **Supervisor** 執行；本 worker 未執行任何一項。

### 無環相依順序（Acyclic DAG）

```text
Action 1：CI-SELECT-TESTS-DEV-FIX-20261228（單檔修復 tests/ci/test_ci_select_tests.py，恢復 dev 綠燈）
   │
   ▼
Action 2：DEV-FIX-9ED733FCA047F00E（PR #586 同步 origin/dev、通過全 CI 並合併）
   │
   ▼
Action 3：受控換版現役派工器 release（載入含 DEV-FIX-9ED733FCA047F00E merge_sha 的新 release）
   │
   ▼
Action 4：CI-FAST-THEN-FULL-20261227（PR #577 同步 origin/dev → 快速檢查 → 獨審核准 → 單次 ci-full → 自動合併）
```

### Action 0：合併本解阻卡前，保護父卡維持 `blocked`

`tools/development-orchestrator/bin/ai_status.py` 的 `unblock_parent_resolution_fields`（L1260–1294）與 `apply_unblock_parent_resolution`（L1305–1356）在 unblock helper 合併且未指定 `PARENT_STATUS`／`resolved_parent_status` 時，預設會將父卡改為 `todo`。

**本文件警示不會自動寫入機器狀態**。整合本卡時，執行 `transition_after_merge` 的流程**必須顯式帶入**：

- `PARENT_STATUS=blocked`
- `PARENT_WAITING_FOR=Supervisor`（或依當時派工安排設為 `Codex2`）
- `PARENT_NEXT`：指向本決議 §4 Action 1–4（說明須待 `CI-SELECT-TESTS-DEV-FIX-20261228` 與 `DEV-FIX-9ED733FCA047F00E` 完成並完成現役 release 換版後才復工）。

### Action 1（立即破除死鎖 — 無須等本 PR 合併即可執行）

由 Supervisor 建立單檔前置卡 `CI-SELECT-TESTS-DEV-FIX-20261228`，並同步更新 `CI-FAST-THEN-FULL-20261227` 與 `DEV-FIX-9ED733FCA047F00E` 的相依／範圍（Owner／Reviewer 依當時空位與異家規則指定，既有卡不藉此改派）：

```bash
STATUS_CLI="/home/hsinping_hung_cctech_support_com/workspace/travel-ai-platform/.artifacts/releases/active/tools/development-orchestrator/bin/ai-status.sh"

# 1. 建立單檔前置卡：僅搬移 PR #577 既有 tests/ci/test_ci_select_tests.py L1611–1626 三項斷言更新
#    （反映 services/application/__main__.py:197 導致 tests/voice_evidence_test.py 保守必選；
#    不放寬選案邏輯、不改 scripts/ci_select_tests.py）。
AI_NAME=Supervisor \
  TASK_PHASE="Tooling" \
  TASK_TITLE="修正 origin/dev 上 tests/ci/test_ci_select_tests.py 三項保守必選斷言回歸" \
  TASK_DEPENDS_ON_JSON='[]' \
  TASK_METADATA_JSON='{"write_scopes":["tests/ci/test_ci_select_tests.py"]}' \
  "$STATUS_CLI" assign CI-SELECT-TESTS-DEV-FIX-20261228 "$FIX_OWNER" "$FIX_REVIEWER"

# 2. 更新父卡相依與縮窄 write_scopes（將 tests/ci/ 縮窄為單檔 tests/ci/test_ci_fast_then_full_workflows.py）
#    保留現任 Owner=Codex2、Reviewer=Antigravity。
AI_NAME=Supervisor \
  TASK_DEPENDS_ON_JSON='["CI-DEDUPE-PUSH-PR-20261227","CI-FULL-GATE-DISPATCHER-20261227","CI-FAST-THEN-FULL-20261227-DEV","CI-SELECT-TESTS-DEV-FIX-20261228","DEV-FIX-9ED733FCA047F00E"]' \
  TASK_METADATA_JSON='{"write_scopes":[".github/workflows/repository-validation.yml",".github/workflows/workbench-browser.yml","scripts/ci_select_tests.py","tests/ci/test_ci_fast_then_full_workflows.py","AI_COLLABORATION_GUIDE.md"]}' \
  "$STATUS_CLI" assign CI-FAST-THEN-FULL-20261227 Codex2 Antigravity

# 3. 更新 PR #586 任務相依，取代原 PR #589 建議等待 PR #577 的循環依賴
#    保留現任 Owner=Codex2、Reviewer=Antigravity。
AI_NAME=Supervisor \
  TASK_DEPENDS_ON_JSON='["CI-SELECT-TESTS-DEV-FIX-20261228"]' \
  "$STATUS_CLI" assign DEV-FIX-9ED733FCA047F00E Codex2 Antigravity
```

### Action 2（Action 1 完成、`dev` 恢復綠燈後）：恢復 `DEV-FIX-9ED733FCA047F00E`（PR #586）

- **先決條件**：`CI-SELECT-TESTS-DEV-FIX-20261228` 為 `done` 且合併至 `origin/dev`，`dev` direct-push `Repository validation` 轉綠。
- **Supervisor 動作**：
  ```bash
  AI_NAME=Supervisor "$STATUS_CLI" resume-blocked DEV-FIX-9ED733FCA047F00E todo \
    "CI-SELECT-TESTS-DEV-FIX-20261228 已修復 dev 綠燈。請在 codex2/dev-fix-9ed733fca047f00e 以 git merge origin/dev 同步（禁 rebase/force push），補驗 test_github_bus.py 對真實 name==display_title=='pr-full/pr-fast/pr-label-only <sha>' payload 的回歸測試後交 Antigravity 獨審。"
  ```
- **後續**：`Antigravity` 獨立審查核准後，由完整 CI 驗證並自動合併。原 [PR #589](https://github.com/ajoe734/travel-ai-platform/pull/589) 記錄「等待 PR #577」的順序，隨本決議正式改為等待 `CI-SELECT-TESTS-DEV-FIX-20261228`，消除循環依賴。

### Action 3（Action 2 完成後）：受控換版現役派工器 release

- **先決條件**：`DEV-FIX-9ED733FCA047F00E` 為 `done` 並取得其 `merge_sha`。
- **動作**：由原生受控 release activation 流程切換 `.artifacts/releases/active` 至包含該 `merge_sha` 的新 release；唯讀確認 `~/.local/state/development-supervisor/runtime-release.json` 之 `loaded` 包含該 `merge_sha`、`advancing: true` 且僅有單一 `supervisor_runtime.py` 行程。

### Action 4（Action 3 完成後）：恢復父卡 `CI-FAST-THEN-FULL-20261227`（PR #577）

- **先決條件**（缺一不可）：
  1. `CI-SELECT-TESTS-DEV-FIX-20261228` 為 `done`。
  2. `DEV-FIX-9ED733FCA047F00E` 為 `done`。
  3. 現役派工器 release 已含 `DEV-FIX-9ED733FCA047F00E` 的 `merge_sha`，且心跳推進。
  4. 本解阻卡已收證（在 Action 1 恢復 `dev` 綠燈後即可正常合併）。
- **Supervisor 動作**（不帶 `TASK_RESUME_HELPER_ID`，因本卡處置維持 `blocked`）：
  ```bash
  AI_NAME=Supervisor "$STATUS_CLI" resume-blocked CI-FAST-THEN-FULL-20261227 todo \
    "前置卡與 DEV-FIX-9ED733FCA047F00E 已合併且現役 release 已換版。請依規劃決議 §4 Action 4 步驟在 codex2/ci-fast-then-full-20261227 同步 origin/dev、驗證 evaluate_full_ci_gate live probe、更新 AI_COLLABORATION_GUIDE.md 並重新交審。"
  ```
- **給父卡 Owner `Codex2` 的具體接回步驟**：
  1. 在 `codex2/ci-fast-then-full-20261227` 執行 `git fetch origin && git merge origin/dev`（已推送分支不可 rebase／force push），確認 `tests/ci/test_ci_select_tests.py` 已與 `origin/dev` 一致，diff 僅保留縮窄後的 4 檔（兩份 workflow、`tests/ci/test_ci_fast_then_full_workflows.py`、`AI_COLLABORATION_GUIDE.md`）。
  2. 唯讀確認新現役 release 已含 `DEV-FIX-9ED733FCA047F00E` 的 `merge_sha`（`git merge-base --is-ancestor`），並實跑唯讀 probe 驗證新現役 `github_bus.py` 的 `evaluate_full_ci_gate` 對 PR #577 live runs 可正確辨識 `pr-full <sha>` 且排除 `pr-fast` / `pr-label-only`。
  3. 更新 `AI_COLLABORATION_GUIDE.md` 證據表：補上新現役 release SHA、probe 結果與最新快速執行紀錄，清除過期佔位字樣。
  4. 執行本機契約測試（`python3 -m pytest tests/ci/test_ci_fast_then_full_workflows.py -v`）、`python3 scripts/validate_repository.py`、`python3 scripts/check_secret_hygiene.py`、`git diff --check`，commit 並普通 push 新候選 SHA。
  5. 等該新 SHA 的快速檢查完成並讀完結果後，以 `CANDIDATE_SHA`／`CANDIDATE_BRANCH`／`PR_URL` `handoff` 給 `Antigravity`；經獨立審查 `approve` 後由派工器加上 `ci-full` 單次觸發同 SHA 完整檢查，待全數 `SUCCESS` 自動合併。

---

## 5. 驗收與證據對照表（`AI_COLLABORATION_GUIDE.md` §0.7）

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| Resolve or route the missing product/contract decision through canonical planning artifacts | 現役 release `54087340` `github_bus.py`（`_non_full_run` L1096–1105、`_workflow_matches_spec` L1350–1361）；PR #586 `github_bus.py`（L1096–1124、L1409–1433）；PR #577 兩份 workflow 與 `tests/ci/test_ci_select_tests.py` L1611–1626；新增本檔 `support/unblock/CI-FAST-THEN-FULL-20261227/CI-FAST-THEN-FULL-20261227-UNBLOCK-PLANNING-DECISION.md` | 現役 `54087340` 唯讀探測 PR #577 live runs：`a0077f0e`（10 筆，含 `52162989493`／`52162989438`）與 `8856ec09`（2 筆：`52183484069`／`52183484056`）皆 `matched_spec=[]`、`non_full=[]` → 規劃決定保留 `run-name:` 並路由給已實作相容邏輯的 `DEV-FIX-9ED733FCA047F00E`（PR #586），不退回無 `run-name:` 設計 | `diff -u` 比對 `54087340` 與 `origin/dev` `7c4303f9` 之 `github_bus.py` 無差異；live probe（`gh api` + 現役 `github_bus.py`）exit `0`；PR #577 `8856ec09` run `52183484069`（PR 合併結果，實際檢出 `5e7bb1cd...`）於 `23:06:58Z` `SUCCESS`、run `52183484056`（無 checkout）於 `22:48:33Z` `SUCCESS`；PR #586 `eb121ea7` run `52171938542`（PR 合併結果，實際檢出 `de4de010...`）與 `dev` push `52115917462`（直檢 `7c4303f9`）皆因 `test_ci_select_tests.py` 3 項斷言失敗 | 純規劃文件，未修改派工器或 workflow；未執行產品 `pytest`、PG、瀏覽器或供應商驗收 |
| Record the decision, scope cut, or explicit follow-up needed by the parent task | §1 四項正式決議、§2 方案 A/B 比較、§4 無環 DAG 與 `Action 0`–`Action 4` | 原「PR #577 等 PR #586 換版 ↔ PR #586 等 PR #577 修 `dev` 紅燈」循環死鎖 → 切分單檔前置卡 `CI-SELECT-TESTS-DEV-FIX-20261228`、將父卡 `tests/ci/` 縮窄為 `tests/ci/test_ci_fast_then_full_workflows.py`、明列 `DEV-FIX-9ED733FCA047F00E` 相依與換版順序 | 唯讀核對 `ai-status.json` 全體非 `done` 任務 `write_scopes`，確認 `tests/ci/` 僅父卡持有、`github_bus.py` 僅 `DEV-FIX-9ED733FCA047F00E` 持有；`python3 scripts/validate_repository.py`、`python3 scripts/check_secret_hygiene.py`、`git diff --cached --check` 皆於提交前實測 exit `0` | 本 worker 無權限執行 `assign` 或跨卡建立任務，須由 Supervisor 執行 Action 1；本 PR 核准後 hosted CI 受 `7c4303f9` 3 項紅燈影響（自舉限制已載明於 §1） |
| Produce task-scoped commit/push/PR evidence for any canonical change | 僅新增本檔（分支 `antigravity/ci-fast-then-full-20261227-unblock-planning-decision`，base `dev`） | 不適用（純文件新增） | commit 附 `LLM-Agent` / `Task-ID` / `Reviewer` trailers，普通 non-force push 並建立對 `dev` 的 PR；核對本機 HEAD == 遠端分支 == PR `headRefOid`，實際 SHA 與 PR URL 見 `handoff` 紀錄 | hosted 完整 CI 交審時為 pending，由 GitHub bus 收錄；因 `dev` 基線 `7c4303f9` 3 項紅燈，待 Action 1 合併後方能綠燈收證 |
| Update the parent task with the concrete unblocked next step | `tools/development-orchestrator/bin/ai_status.py`（`unblock_parent_resolution_fields` L1260–1294、`apply_unblock_parent_resolution` L1305–1356、`command_assign` L1943–2015）；本檔 §4 Action 0 與 Action 4 | 不適用（遵循單任務寫入邊界，不直接改寫父卡） | 已唯讀核對 `ai_status.py` 預設行為（未傳 `PARENT_STATUS` 會將父卡設為 `todo`）並於 §4 Action 0 要求顯式帶入 `PARENT_STATUS=blocked`；§4 Action 4 提供父卡 `Codex2` 5 項具體接回步驟 | 文件警示不會自動寫入狀態，須由合併流程顯式傳入 `PARENT_STATUS=blocked`、`PARENT_WAITING_FOR` 與 `PARENT_NEXT` |
