# FV1-UI-WORKSPACE 解卡診斷與處置紀錄

- 更新時間：2026-12-29
- 本卡分支：`antigravity/fv1-ui-workspace-unblock-manual-unblock`（沿原分支接續，未另建分支、未 rebase／amend／force-push）
- 歷史保留：
  - `antigravity2/fv1-ui-workspace-unblock-manual-unblock` 的 `26fa6821c0b9653301fe6067d1677fe38d82ec2d`（診斷提交，fast-forward 保留）
  - 前候選 `af9fc0b8217cfcff7918805a85ace78af7ccd87f`（PR #581，`test_thread_lease.py` 隔離授權修正，原封保留）
- 同步基線：`origin/dev` `0c2bf83152346ff757e0e0c99c0f1e68f2217edb`（正常 `git merge origin/dev` 得合併提交 `a892e0ddb33d1a929abe00586f03d563425589d4`，無衝突；確認已包含 `62d8426d3dc2ac636beb1a14bedaccf10299483e` PR #586 的選案修正，另含 `5d14764d` PR #592 與 `0c2bf831` PR #594）
- 異動範圍嚴格限定：`tests/db/full_v1_execution/test_thread_lease.py` 與本文件；**未修改** `scripts/ci_select_tests.py`、`tests/ci/test_ci_select_tests.py` 或任何共用 fixture／產品程式。
- 依賴狀態：`FV1-APP-SINGLE-ENTRY` 已 `done`，merge `f1ac4169`（PR #572），已在 `origin/dev`，不是卡點。

## 實際處置與共用 fixture 差異核對

`26fa6821` 原本只做診斷，建議擴充父卡 `write_scopes`。`af9fc0b8` 已直接交付 `tests/db/full_v1_execution/test_thread_lease.py` 的最小修正；本次同步 `origin/dev` 至 `0c2bf831` 後核對 `7c4303f9..origin/dev` 未變更任何相關 fixture 或 `services/workbench/`，故完整保留 `af9fc0b8` 的 `test_thread_lease.py`（未再更動程式碼）：

1. 在 `test_workbench_confirmation_cannot_rebind` 簽章補入 `admin_database_url`（保留 `conn`、`stores`、`app_database_url`、`stage`）。
2. 在 `start(conn, x)` 之後、呼叫 `service.propose_service_revision` 之前，以 `admin_database_url` 取得 `pg_advisory_lock(61)`：
   - 若 `public.scope_event` 尚未存在，安裝 `services/organization/install.sql`（`store_membership.store_role` 由該擴充定義，不在 `db/migrations/0001..0018` 中；已確認 `db/migrations/` 零命中 `store_role`／`scope_event`）。
   - 只把該 `(tenant, actor)` 的有效列（`revoked_at IS NULL`）之 `store_membership.store_role` 更新為 `'OPERATOR'`，並斷言 `rowcount == 1`。
   - `finally` 釋放 `pg_advisory_unlock(61)`。
3. **未匯入**母卡分支才有的 `grant_proposal_operator`，**未改**共用 `stores` fixture，也**未改** `tests/db/full_v1_execution/_helpers.py`。
4. 保留未帶 `reply_binding` 遭拒、`confirmation` 與 `dispatch` 兩階段 `REPLY_LEASE` 以及任務狀態不變的全部斷言，並將三處 `pytest.raises(PermissionError)` 收緊為比對 `work_repository.proposal_fence` 的錯誤訊息（`_require_proposal_writer` 拋出無訊息 `PermissionError()`）：
   - 未帶 `reply_binding` 的 `service.propose_service_revision(**args)`：`match="missing or ambiguous proposal lease"`
   - `work_repository.check_work_fence(conn, tenant, work["id"])`：`match="proposal lease"`
   - `confirmation` 階段的 `approve()`：`match="proposal lease"`
5. `VIEWER` 提案遭拒仍由母卡 `FV1-UI-WORKSPACE` 測試驗證。

### 與現行共用 fixture 差異核對（無重複設定）

| 元件／fixture | 既有責任（`0c2bf831`） | 是否安裝 `services/organization/install.sql`／設定 `store_role` | `test_thread_lease.py` 做法與避免重複機制 |
| --- | --- | --- | --- |
| `tests/db/conftest.py::_migrated_schema` | 執行 `db/migrate.py upgrade`（`0001..0018`），建立 `eng02_test_app_user` 並 `GRANT app_role` | 否（`0001..0018` 無 `store_role`／`scope_event`） | 沿用該 fixture，不重複遷移或建角色 |
| `tests/db/full_v1_schema/test_thread.py::stores` | 呼叫 `seed.baseline`、`seed.enroll` 建立合成據點與成員 | 否（`enroll` 僅插入 `tenant_id, actor_id, login_role`；安裝擴充後預設 `'VIEWER'`） | 沿用 `stores`，不改寫共用 fixture，不影響其他測試的預設權限假設 |
| `tests/db/full_v1_execution/_helpers.py::setup_store` | 呼叫 `seed.baseline`、`seed.enroll` 並寫入 `source_account` | 否（未安裝擴充亦未設定 `store_role`） | 未改 `_helpers.py` 亦未重複呼叫 `setup_store` |
| `tests/full_v1_browser/api_server.py` | 叢集層級初始化使用 `pg_advisory_lock(61)` | 依 `run_full_v1` 隔離流程 | 對齊使用同一把 advisory lock `61`，以 `to_regclass('public.scope_event') IS NULL` 守衛避免同 session 重複執行 DDL，`finally` 釋放鎖 |

## 修正前失敗證據（`e54ca992`，PR #576）

- PR #576（`antigravity/fv1-ui-workspace`），PR head SHA：`e54ca992da25c984cd53953db6364a4652edb183`
- Workflow：`Repository validation` run `52122327420`（事件：`pull_request`，**PR 合併結果**實際檢出 SHA：`e3a5776676450c60699229a3e7c1378c831d65d0`）
- Job：`db-repository-tests`（`161169937429`）結果：`5 failed, 1694 passed, 629 warnings`
  - `tests/db/full_v1_execution/test_thread_lease.py::test_claim_race_and_return`：PASSED
  - `tests/db/full_v1_execution/test_thread_lease.py::test_workbench_confirmation_cannot_rebind[confirmation]`：FAILED — `tests/db/full_v1_execution/test_thread_lease.py:134` -> `services/workbench/service.py:156` -> `services/workbench/repository.py:485` (`_require_proposal_writer`) -> `services/workbench/repository.py:344: PermissionError`
  - `tests/db/full_v1_execution/test_thread_lease.py::test_workbench_confirmation_cannot_rebind[dispatch]`：FAILED — 同上 `PermissionError`
- 同次 PR #576 CI 其餘失敗（**皆非本卡 scope，留由母卡修復**）：
  - `db-repository-tests`（run `52122327420`, job `161169937429`）另 3 項：`test_decision_worker_reconnect[lost-approval]`、`test_decision_worker_reconnect[lost-approval-and-partner-response]`、`test_personal_read_survives_reconnect_without_marking_channel_or_work_done`
  - `workbench-api-browser`（run `52122327416`, job `161169828185`）：`SHAPE-01` 於 `chromium` / `firefox` / `webkit` 失敗（`workbench-browser` job `161169828445` 為 SUCCESS）

## 兩版驗證紀錄（嚴格區分 `af9fc0b8` 與新候選）

### 一、舊候選 `af9fc0b8217cfcff7918805a85ace78af7ccd87f`（PR #581，基線 `7c4303f9`）

> **版本聲明**：以下 hosted 結果與前輪 Claude 核准（`reviewed_sha=af9fc0b8...`）**僅屬於舊候選 `af9fc0b8`**，不得移用於合併 `origin/dev` 後的新候選 SHA。

- 執行類型：**PR 合併結果**（`pull_request`），PR head SHA：`af9fc0b8217cfcff7918805a85ace78af7ccd87f`，實際檢出 SHA：`a71d5edecdf97029e603bca18ce4fded79d00cb3`（`Merge af9fc0b8217cfcff7918805a85ace78af7ccd87f into 7c4303f98e0927f2c5c78de315c23c4196b2bc0a`）。
- `Repository validation` run `52130545908`（整體 `failure`）：
  - `db-repository-tests`（job `161196135189`）：**SUCCESS** — `1696 passed, 643 warnings in 951.39s (0:15:51)`。明確通過：
    - `tests/db/full_v1_execution/test_thread_lease.py::test_claim_race_and_return` PASSED
    - `tests/db/full_v1_execution/test_thread_lease.py::test_workbench_confirmation_cannot_rebind[confirmation]` PASSED
    - `tests/db/full_v1_execution/test_thread_lease.py::test_workbench_confirmation_cannot_rebind[dispatch]` PASSED
  - `db-migration-lifecycle`（job `161196135499`）：**SUCCESS**。
  - `validate`（job `161196135545`）：**FAILURE** — `3 failed, 8620 passed, 1449 warnings in 1394.72s (0:23:14)`；失敗項目皆為 `62d8426d` 合入前的 `tests/ci/test_ci_select_tests.py::test_selection_on_the_current_repository` 三組參數：
    - `services/billing/export.py`（`tests/full_v1/billing/` / `tests/voice_evidence_test.py`）
    - `tools/development-orchestrator/common.py`（`tests/eng09_scripts_test.py` / `tests/voice_evidence_test.py`）
    - `AGENTS.md`（`tests/eng09_scripts_test.py` / `tests/voice_evidence_test.py`）
- `Workbench browser` run `52130545909`（整體 `success`；因異動包含 `tests/db/full_v1_execution/test_thread_lease.py` 觸發）：
  - `workbench-browser`（job `161196135697`）：**SUCCESS**（`63 passed`）。
  - `workbench-api-browser`（job `161196135304`）：**SUCCESS**（所有必要 API browser 案例於 chromium / firefox / webkit 及 touch 專案全過）。

### 二、新候選（沿 `af9fc0b8` 合併 `origin/dev` `0c2bf83152346ff757e0e0c99c0f1e68f2217edb`）

- 合併提交：`a892e0ddb33d1a929abe00586f03d563425589d4`（含 `62d8426d3dc2ac636beb1a14bedaccf10299483e` PR #586）；加上本文件更新後的最終候選完整 SHA 以 PR #581 head 與 `handoff` 回執為準。
- **本機實跑（合併後工作樹 `a892e0dd`，全數 exit 0）**：
  - `python3 -B -m pytest -p no:cacheprovider -v tests/ci/test_ci_select_tests.py::test_selection_on_the_current_repository`：**6 passed in 135.46s (0:02:15)**（exit 0）：
    - `services/billing/export.py-tests/full_v1/billing/-tests/voice_evidence_test.py-True` PASSED
    - `scripts/verify_travel_voice.py-tests/test_travel_voice_quote_evidence.py-tests/full_v1/billing/-False` PASSED
    - `clients/full_v1/thread-workbench.mjs-tests/full_v1_interaction/test_client.py-tests/test_travel_voice_quote_evidence.py-False` PASSED
    - `tests/fixtures/ragflow_live/judge-cases.json-tests/test_evidence_judge_measurement.py-tests/full_v1/billing/-False` PASSED
    - `tools/development-orchestrator/common.py-tests/eng09_scripts_test.py-tests/voice_evidence_test.py-True` PASSED
    - `AGENTS.md-tests/eng09_scripts_test.py-tests/voice_evidence_test.py-True` PASSED
  - `python3 -m py_compile tests/db/full_v1_execution/test_thread_lease.py`：exit 0
  - `python3 scripts/validate_repository.py`：exit 0（12 originals / 1664 links / 5 JS）
  - `node tests/prototype-regression.cjs`：exit 0（18/18 passed）
  - `python3 scripts/full_v1_inventory.py`：exit 0
  - `python3 -B -m pytest -p no:cacheprovider -q tests/full_v1/inventory`：exit 0（12 passed in 2.68s）
  - `python3 scripts/eng09_preflight.py --env-file .env.example --example`：exit 0
  - `python3 scripts/check_secret_hygiene.py`：exit 0
  - `node tests/workbench_frontend_test.cjs`：exit 0（11/11 passed）
  - `python3 -B -m pytest -p no:cacheprovider -q tests/workbench_service_test.py`：exit 0（43 passed in 5.41s）
  - `! grep -n "grant_proposal_operator" tests/db/full_v1_execution/test_thread_lease.py`：exit 0（無命中）
  - `git diff --check`：exit 0
  - （本文件最後寫入後已重跑 `validate_repository.py`、`check_secret_hygiene.py` 與 `git diff --check` 確認 exit 0。）
- **本機未執行／待新候選 hosted CI（嚴格標記 NOT RUN / pending）**：
  - 本 VM 未安裝 PostgreSQL／`psycopg`，且規則禁止啟動開發伺服器、Playwright 或 Docker Compose。
  - 因此新候選的以下項目在本機為 **NOT RUN**，須於推送後在 PR #581 對應新 SHA 的 hosted CI 及 Claude 獨審後 `ci-full` 門檻完成收證（交審時為 **pending**）：
    - `test_thread_lease.py::test_claim_race_and_return`
    - `test_thread_lease.py::test_workbench_confirmation_cannot_rebind[confirmation]`
    - `test_thread_lease.py::test_workbench_confirmation_cannot_rebind[dispatch]`
    - 正式 PostgreSQL：`Repository validation` 的 `db-migration-lifecycle`、`db-repository-tests`
    - 瀏覽器：`Workbench browser` 的 `workbench-browser`、`workbench-api-browser`
    - 完整 CI：`Repository validation`（`validate`、`db-migration-lifecycle`、`db-repository-tests`）與符合 `paths` 的 `Workbench browser`（`workbench-browser`、`workbench-api-browser`）全數 `SUCCESS`
- **基準二（PR #576 `e54ca992` 暫時套用本修正）**：仍為 **NOT RUN**（本卡不可改寫 PR #576 分支），待母卡合併含本修正的 `origin/dev` 後於 PR #576 同版 hosted `db-repository-tests` 佐證。

## §0.7 交付驗證證據表

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| 根因診斷與 `test_workbench_confirmation_cannot_rebind` 隔離授權 | `tests/db/full_v1_execution/test_thread_lease.py`、`services/organization/install.sql`、`services/workbench/repository.py` (`_require_proposal_writer`) | 舊版 PR #576 `e54ca992`（檢出 `e3a57766`）兩參數拋出無訊息 `PermissionError` → `af9fc0b8` 以 `pg_advisory_lock(61)` 守衛安裝組織擴充並僅授權該 `(tenant, actor)` 有效列為 `OPERATOR`；本次合併 `origin/dev` `0c2bf831` 確認無 fixture 衝突、保留原檔 | `e54ca992`：run `52122327420` / job `161169937429`；`af9fc0b8`（檢出 `a71d5ede`）：run `52130545908` / job `161196135189` **SUCCESS**（`1696 passed`，`test_claim_race_and_return` 與兩參數 `test_workbench_confirmation_cannot_rebind` 皆 PASSED）；新候選本機 `py_compile` exit 0、`grep grant_proposal_operator` 無命中 | **新候選** PG 實跑本機 **NOT RUN**，待 PR #581 新 SHA hosted `db-repository-tests`（pending）；舊結果不可移用 |
| 與現行共用 fixture 差異核對（無重複設定） | `tests/db/conftest.py::_migrated_schema`、`tests/db/full_v1_schema/test_thread.py::stores`、`db/seeds/full_v1/__init__.py`、`tests/db/full_v1_execution/_helpers.py::setup_store`、`tests/full_v1_browser/api_server.py` | 核對 `7c4303f9..0c2bf831` 零異動，確認 `0001..0018` 無 `store_role`／`scope_event` 且 `stores`/`setup_store` 均未安裝擴充或授權；`to_regclass('public.scope_event') IS NULL` 與 lock `61` 避免重複 DDL | `git diff --stat 7c4303f9..origin/dev -- ...`（零差異）、`grep -rn "store_role\|scope_event" db/migrations/`（零命中） | 同上，待新候選 hosted CI 驗證 |
| 對話綁定 `PermissionError` 與兩階段 `REPLY_LEASE` 斷言 | `tests/db/full_v1_execution/test_thread_lease.py`、`db/repository/work_repository.py` (`proposal_fence`) | 三處收緊為 `match="missing or ambiguous proposal lease"` 及兩處 `match="proposal lease"`，完整保留 `REPLY_LEASE` 與任務不變斷言 | `af9fc0b8`（檢出 `a71d5ede`）job `161196135189` 兩參數 PASSED；新候選靜態未更動 | 新候選 PG 實跑待 hosted CI（pending）；基準二待 PR #576 合併後驗證 |
| `origin/dev` 選案修正整合（`62d8426d`）與本機快檢 | 正常 `git merge origin/dev`（`0c2bf831`）得 `a892e0dd`；未修改 `scripts/ci_select_tests.py` 或 `tests/ci/test_ci_select_tests.py` | `af9fc0b8` `validate`（job `161196135545`）3 例選案失敗 → 新候選合併後本機 6/6 全數通過 | `git merge-base --is-ancestor 62d8426d HEAD` exit 0；`pytest -v tests/ci/test_ci_select_tests.py::test_selection_on_the_current_repository` exit 0（`6 passed in 135.46s`）；`validate_repository`（12/1664/5）、`prototype-regression`（18/18）、`full_v1_inventory`、`tests/full_v1/inventory`（12/12）、`eng09_preflight --env-file .env.example --example`、`check_secret_hygiene`、`workbench_frontend_test`（11/11）、`tests/workbench_service_test.py`（43/43）、`git diff --check` 全數 exit 0 | 新候選完整 `validate`／DB／瀏覽器／`ci-full` 待 hosted CI（pending）；舊 `af9fc0b8` 瀏覽器 run `52130545909` SUCCESS 不得移用 |
| 新 SHA 獨審與母卡 `FV1-UI-WORKSPACE` 下一步交接 | 本文件與 `handoff` 回執 | 舊簽核僅屬 `af9fc0b8`；新 SHA 正式送 Claude 獨審（首輪列全問題並逐項回歸） | 見 PR #581 與 `ai-status.sh handoff` 回執 | 合併後須回報母卡實際 **merge SHA** 與初始化效果；母卡產品缺口與驗收**不因本卡結案而視為完成** |

## 給母卡 `FV1-UI-WORKSPACE` 的明確下一步

- 本卡 PR #581 經新 SHA Claude 獨審與完整 CI（`Repository validation`、`Workbench browser` 全數 `SUCCESS`）合併至 `dev` 後，由派工流程回報母卡實際 **merge SHA**（區別於 candidate SHA）與隔離授權初始化效果：`test_thread_lease.py` 在 `pg_advisory_lock(61)` 下僅於缺少 `public.scope_event` 時安裝 `services/organization/install.sql` 並僅將該 `(tenant, actor)` 有效成員列設為 `OPERATOR`（`rowcount == 1`），不改動共用 `stores` fixture 與 `_helpers.py`，且不需再擴充母卡 `write_scopes`。
- `FV1-UI-WORKSPACE` 沿 `e54ca992` 正常合併含本修正的 `origin/dev`（不要 rebase 或 force push）。
- 保留並完成母卡其餘修復與驗收：重現並修復 `workbench-api-browser` 的失敗（目前 PR #576 `e54ca992` 為 `SHAPE-01` 於 `chromium` / `firefox` / `webkit` 失敗，run `52122327416` / job `161169828185`）、`test_decision_worker_reconnect` 兩例與 `test_notification_center_reconnect` 一例（run `52122327420` / job `161169937429`），並保留 `VIEWER` 提案遭拒測試驗證。
- 再取得母卡同版完整 CI（`Repository validation` 與 `Workbench browser` 全數 `SUCCESS`）與 Claude 獨審。
- **母卡的產品缺口與驗收不因本卡結案而視為完成。**
