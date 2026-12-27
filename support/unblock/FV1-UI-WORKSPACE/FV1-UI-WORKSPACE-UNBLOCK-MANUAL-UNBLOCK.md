# FV1-UI-WORKSPACE 解卡診斷與處置紀錄

- 更新時間：2026-12-27
- 本卡分支：`antigravity/fv1-ui-workspace-unblock-manual-unblock`
- 原提交保留：`antigravity2/fv1-ui-workspace-unblock-manual-unblock` 的 `26fa6821c0b9653301fe6067d1677fe38d82ec2d`（未改寫、以 fast-forward 接續）
- 同步基線：`origin/dev` `7c4303f98e0927f2c5c78de315c23c4196b2bc0a`（`behind 0`）
- 依賴狀態：`FV1-APP-SINGLE-ENTRY` 已 `done`，merge `f1ac4169`（PR #572），已在 `origin/dev`，不是卡點。

## 實際處置（直接交付測試修正）

26fa6821 原本只做診斷，建議擴充父卡 `write_scopes`。依最新派工指示，本卡直接交付 `tests/db/full_v1_execution/test_thread_lease.py` 的最小修正，不再等母卡擴充範圍：

1. 在 `test_workbench_confirmation_cannot_rebind` 簽章補入 `admin_database_url`（保留 `conn`、`stores`、`app_database_url`、`stage`）。
2. 在 `start(conn, x)` 之後、呼叫 `service.propose_service_revision` 之前，以 `admin_database_url` 取得 `pg_advisory_lock(61)`：
   - 若 `public.scope_event` 尚未存在，安裝 `services/organization/install.sql`（`store_membership.store_role` 由該擴充定義，不在 `db/migrations/0001..0017` 中，單檔對乾淨隔離 PG 執行時也必須具備該欄位；加鎖與 `tests/full_v1_browser/api_server.py` 一致）。
   - 只把該 `(tenant, actor)` 的有效列（`revoked_at IS NULL`）之 `store_membership.store_role` 更新為 `'OPERATOR'`，並斷言 `rowcount == 1`。
   - `finally` 釋放 `pg_advisory_unlock(61)`。
3. **未匯入**母卡分支才有的 `grant_proposal_operator`，**未改**共用 `stores` fixture，也**未改** `tests/db/full_v1_execution/_helpers.py`。
4. 保留未帶 `reply_binding` 遭拒、`confirmation` 與 `dispatch` 兩階段 `REPLY_LEASE` 以及任務狀態不變的全部斷言，並將三處 `pytest.raises(PermissionError)` 收緊為比對 `work_repository.proposal_fence` 的錯誤訊息（`_require_proposal_writer` 拋出無訊息 `PermissionError()`）：
   - 未帶 `reply_binding` 的 `service.propose_service_revision(**args)`：`match="missing or ambiguous proposal lease"`
   - `work_repository.check_work_fence(conn, tenant, work["id"])`：`match="proposal lease"`
   - `confirmation` 階段的 `approve()`：`match="proposal lease"`
5. `VIEWER` 提案遭拒仍由母卡 `FV1-UI-WORKSPACE` 測試驗證。

## `e54ca992` 修正前失敗證據（hosted CI）

- PR #576（`antigravity/fv1-ui-workspace`），PR head SHA：`e54ca992da25c984cd53953db6364a4652edb183`
- Workflow：`Repository validation` run `52122327420`（事件：`pull_request`，**PR 合併結果**實際檢出 SHA：`e3a5776676450c60699229a3e7c1378c831d65d0`）
- Job：`db-repository-tests`（`161169937429`）結果：`5 failed, 1694 passed, 629 warnings`
  - `tests/db/full_v1_execution/test_thread_lease.py::test_claim_race_and_return`：PASSED
  - `tests/db/full_v1_execution/test_thread_lease.py::test_workbench_confirmation_cannot_rebind[confirmation]`：FAILED — `tests/db/full_v1_execution/test_thread_lease.py:134` -> `services/workbench/service.py:156` -> `services/workbench/repository.py:485` (`_require_proposal_writer`) -> `services/workbench/repository.py:344: PermissionError`
  - `tests/db/full_v1_execution/test_thread_lease.py::test_workbench_confirmation_cannot_rebind[dispatch]`：FAILED — 同上 `PermissionError`
- 同次 PR #576 CI 其餘失敗（**皆非本卡 scope，留由母卡修復**）：
  - `db-repository-tests`（run `52122327420`, job `161169937429`）另 3 項：`test_decision_worker_reconnect[lost-approval]`、`test_decision_worker_reconnect[lost-approval-and-partner-response]`、`test_personal_read_survives_reconnect_without_marking_channel_or_work_done`
  - `workbench-api-browser`（run `52122327416`, job `161169828185`）：`SHAPE-01` 於 `chromium` / `firefox` / `webkit` 失敗（`workbench-browser` job `161169828445` 為 SUCCESS）

## `origin/dev` `validate` 既有選案器失敗基準對照

- `origin/dev` push `7c4303f98e0927f2c5c78de315c23c4196b2bc0a`：
  - Workflow：`Repository validation` run `52115917462`（事件：`push`，實際檢出 SHA：`7c4303f98e0927f2c5c78de315c23c4196b2bc0a`）
  - `validate`（job `161149363716`）：`3 failed, 8620 passed`，全數為 `tests/ci/test_ci_select_tests.py::test_selection_on_the_current_repository` 三組參數：
    - `services/billing/export.py` (`tests/full_v1/billing/` / excluded `tests/voice_evidence_test.py`)
    - `tools/development-orchestrator/common.py` (`tests/eng09_scripts_test.py` / excluded `tests/voice_evidence_test.py`)
    - `AGENTS.md` (`tests/eng09_scripts_test.py` / excluded `tests/voice_evidence_test.py`)
  - `db-migration-lifecycle`（job `161149363972`）：SUCCESS
  - `db-repository-tests`（job `161149363269`）：SUCCESS
- PR #576 `e54ca992`（run `52122327420`, job `161169937764`）`validate` 呈現完全相同的 3 項 `test_ci_select_tests.py` 失敗（`3 failed, 8712 passed`）。
- **合併門檻聲明**：不因 `dev` 既有選案器失敗而放寬規則；**合併前仍須補齊完整 CI（`validate`、`db-migration-lifecycle`、`db-repository-tests` 全數 `SUCCESS`）**。

## 隔離 PostgreSQL 驗證與環境限制

- 本機無法執行 PostgreSQL：此 VM 未安裝 PostgreSQL（`postgres`、`pg_ctl`、`initdb`、`psql`、`pg_isready` 皆不存在，無 `/usr/lib/postgresql/`）、未安裝 `psycopg`（`ModuleNotFoundError: No module named 'psycopg'`），且 VM 規則禁止啟動 Docker Compose / 開發伺服器 / Playwright。
- **基準一（最新 `origin/dev` `7c4303f9` + 本修正）**：將於本卡 PR 推送後，由 hosted `Repository validation` 的 `db-repository-tests` 實跑佐證（交審時標示 pending，合併前必為 `SUCCESS`）。
- **基準二（PR #576 `e54ca992` 暫時套用本修正）**：已附 `e54ca992` 修正前 hosted 失敗結果，並已完成 `e54ca992:services/workbench/repository.py`（`_store_role`、`_require_proposal_writer`、`create_proposal_work`、`_review_digest`、`approve_decision_and_enqueue_execution`）與 `service.py` 靜態核對，確認 `OPERATOR` 授權在提案前即生效且不會阻擋 `approve()` 內的 `_require_proposal_writer`；因本機無 PG 且本卡不可改寫 PR #576 分支，此基準實跑結果標記為 **NOT RUN（待母卡沿 `e54ca992` 合併含本修正的 `origin/dev` 後於 PR #576 同版 hosted `db-repository-tests` 佐證）**。

## §0.7 交付驗證證據表

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| 根因診斷與 `test_workbench_confirmation_cannot_rebind` 授權修正 | `tests/db/full_v1_execution/test_thread_lease.py`、`services/organization/install.sql`、`services/workbench/repository.py` (`_require_proposal_writer`) | 舊版 PR #576 `e54ca992`（合併檢出 `e3a57766`）兩參數皆在 `test_thread_lease.py:134` 拋出無訊息 `PermissionError` → 本卡改以 `admin_database_url` 在 `pg_advisory_lock(61)` 下確保安裝組織擴充並只將該 `(tenant, actor)` 有效列設為 `OPERATOR` | 舊版：run `52122327420` / job `161169937429`；新版：`py_compile` exit 0、`grep grant_proposal_operator` 無命中、`git diff --stat` 僅改該測試檔 (+18/-4) | 本機無 PG/psycopg，無法本機實跑 `pytest tests/db`；待本卡 PR hosted `db-repository-tests` 驗證 |
| 對話綁定 `PermissionError` 與兩階段 `REPLY_LEASE` 斷言 | `tests/db/full_v1_execution/test_thread_lease.py`、`db/repository/work_repository.py` (`proposal_fence`) | 原本三處僅檢查 `PermissionError`（可能誤吞角色不足）→ 改以 `match="missing or ambiguous proposal lease"` 及兩處 `match="proposal lease"`，並完整保留 `REPLY_LEASE` 與任務不變斷言 | 靜態對照 `db/repository/work_repository.py:492-514`（`proposal_fence`）與 `services/workbench/repository.py:342-344`（`_require_proposal_writer` 無訊息 `PermissionError`）；`py_compile` exit 0 | 同上，實跑待本卡 PR hosted `db-repository-tests` |
| 雙基準隔離 PG 實跑（`origin/dev` 與 `e54ca992`） | 同上 | 已附 `e54ca992` 修正前失敗證據；兩基準修正後尚待 hosted 實跑 | 基準一待本卡 PR `db-repository-tests`；基準二待母卡合併後於 PR #576 hosted `db-repository-tests` | **NOT RUN（本機）**：VM 無 PostgreSQL／`psycopg`，且禁開 Docker Compose；不可改寫 PR #576 分支 |
| 本機快速檢查與 `dev` `validate` 基準對照 | `tests/workbench_service_test.py`、`scripts/validate_repository.py`、`tests/ci/test_ci_select_tests.py` | `origin/dev` `7c4303f9` 已有 3 項 `test_ci_select_tests.py` 失敗，與 PR #576 相同 | 本機（本修正版工作樹）：`py_compile` 0、`validate_repository.py` 0（12 originals / 1662 links / 5 JS）、`prototype-regression.cjs` 0（18/18）、`full_v1_inventory.py` 0、`tests/full_v1/inventory` 0（12/12）、`eng09_preflight.py --example` 0、`check_secret_hygiene.py` 0、`workbench_frontend_test.cjs` 0（11/11）、`tests/workbench_service_test.py` 0（43/43）；基準 `dev` run `52115917462` / job `161149363716` | 合併前仍須完整 CI（含 `validate`、`db-migration-lifecycle`、`db-repository-tests`）全數 `SUCCESS` |
| 母卡 `FV1-UI-WORKSPACE` 下一步交接 | 本文件與 handoff 訊息 | 舊診斷建議擴充母卡 `write_scopes` → 更新為本卡直接交付測試修正，給出母卡明確下一步 | 見下方「給母卡 `FV1-UI-WORKSPACE` 的下一步」 | 母卡的產品缺口與驗收**不因本卡結案而視為完成** |

## 給母卡 `FV1-UI-WORKSPACE` 的明確下一步

- `FV1-UI-WORKSPACE` 沿 `e54ca992` 正常合併含本修正的 `origin/dev`（不要 rebase 或 force push）。
- 重現並修復 `workbench-api-browser` 的失敗（目前 PR #576 `e54ca992` 為 `SHAPE-01` 於 `chromium` / `firefox` / `webkit` 失敗，run `52122327416` / job `161169828185`），以及其餘母卡範圍內的 `db-repository-tests` 失敗（`test_decision_worker_reconnect` 兩例與 `test_notification_center_reconnect` 一例，run `52122327420` / job `161169937429`）。
- 再取得同版完整 CI（`Repository validation` 與 `Workbench browser` 全數 `SUCCESS`）與 Claude 獨審。
- `VIEWER` 提案遭拒仍由母卡測試驗證。
- **母卡的產品缺口與驗收不因本卡結案而視為完成。**
