# FV1-EXECUTION 交付與驗收對照

契約來源：[work-execution-contract.md](../../../docs/sd/work-execution-contract.md)、[14-full-v1-acceptance.md](../../../docs/architecture/travel-ai-operating-heart/14-full-v1-acceptance.md)（F10、UI-03/10/11/12、J-11/15/16、V1-AT-028..035/045/046/049/055/057）。

本文件依 [AI_COLLABORATION_GUIDE.md §0.7](../../../AI_COLLABORATION_GUIDE.md) 記錄實作依據、本機驗證與待 hosted CI（PostgreSQL 16）執行之項目。

## FV1-UI-MERCHANT-DEV-3 排程授權隔離

### 2026-12-27 退修中的定位與證據（候選 `36e17a54` 之後）

本輪先針對 review 的 F2--F4 界線修正，尚未交審。`36e17a54` 的
`_default_schedule_auth_check` 自行建立 `WorkbenchAuthority`，因此沒有帶入
`PostgresExecutionStorage.authorization_factory` 的 `permits_cb`／`authority_factory`；它也只
逐筆檢查 grant 的生命週期，沒有呼叫派送時的 `validate_issue`／`find_covering_grant`／`covers`。
晚到拒絕則只寫 work event，沒有 outbox 或 escalation。

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令與結果 | 未驗項／限制 |
| --- | --- | --- | --- | --- |
| F2/F3：排程閘道與派送採不同 authority、grant scope 規則重複 | `services/execution/engine.py::_default_schedule_auth_check` 改接收相容的 optional `authorization_factory`；`PostgresExecutionStorage` 將實際派送用 factory 同時傳進 `evaluate_due_schedules`。`services/authorization/service.py::is_execution_authorization_effective` 與 `repository.py::preview_recheck` 是唯讀完整入口。 | 舊 `8817d0f5` 靜態路徑固定新建 `WorkbenchAuthority(conn, tenant_id)`、grant 僅比 `operation`（上方舊碼摘錄）；修正版經注入的同一 authority，執行 approval/grant 有效性、`validate_issue`、唯一 covering grant 與 `covers`。預覽不取寫入列鎖、不寫 `AuthorizationUse`／item binding。 | `/tmp/venv/bin/python -B -m pytest -q tests/full_v1/execution/test_schedule_authorization_isolation.py tests/full_v1/authorization/test_standing_rules.py tests/authorization_service_test.py`：86 passed；PG 新案例見下一列。 | 本 VM 無 DB URL，舊 SHA 的 PostgreSQL 動態重現及修正版 PG 實跑均待相同候選 hosted `db-repository-tests`；靜態舊碼不是動態通過宣告。 |
| F4：閘道後晚到授權拒絕的 downstream 紀錄 | `services/execution/engine.py::record_schedule_blocked` 成為 gate 與 TX1 late rejection 的共同路徑；`PostgresExecutionStorage.record_schedule_blocked` 接用它。 | 舊版 `worker.py` 只 `append_work_event`；修正版同時建立 work event、outbox，並在提供 owner 時 idempotent escalation。 | 同上；`tests/db/full_v1_execution/test_standing_rule_schedule.py` 收集為 1 skipped。 | 現有記憶體替身沒有 outbox/escalation repository，保留其最小 event assertion；PG 正式 assert 待補。 |
| F1/F4：正式 grant 排程、晚到 PAUSE 與恢復 | `tests/db/full_v1_execution/test_standing_rule_schedule.py::test_real_pause_after_gate_blocks_only_one_due_grant_schedule_in_pg` 以 `AuthorizationService`／`PostgresAuthorizationRepository` 建 `AUTHORITY_GRANT`、三個 Work／ExecutionAuthorization／AuthorizationUse。 | 舊 `8817d0f5` 的 `ExecutionWorker.dispatch_task` savepoint 外沒有接住 `AuthorizationError`；以現有三筆 due schedule minimal fixture 呼叫舊版 `run_due_schedules` 的實際結果為 `OLD_REPRO=AuthorizationError:UNVERIFIED_APPROVAL_REJECTED: standing rule paused after schedule gate`（exit 1，迴圈在中間筆中斷）。新案在唯讀 gate 後由第二個已提交連線執行正式 `pause_standing_rule`，中間項 BLOCK、兩側 DISPATCH，且 resume 後以原 `business_key` 派送一次。 | 舊 SHA probe：`/tmp/venv/bin/python -B -c ...`（exit 1，暫存 detached worktree，已移除）；修正版單元：`/tmp/venv/bin/python -B -m pytest -q tests/full_v1/execution/test_schedule_authorization_isolation.py`（2 passed）。PG 檔：2 skipped（本機無 DB URL）；`python3 -m py_compile tests/db/full_v1_execution/test_standing_rule_schedule.py` exit 0。 | 需 hosted `db-repository-tests` 實跑同 SHA 正式 PostgreSQL 路徑；舊 SHA PG 動態 probe 受同一 DB 限制，以上舊版重現是正式 `run_due_schedules` 的記憶體儲存／外部 mock 邊界，非 PG 宣告。 |
| F1/F2：撤回、到期、範圍漂移、cross-tenant 都須在排程入口拒絕 | `test_due_grant_schedules_fail_closed_for_revoke_expiry_scope_and_cross_tenant_ref` 以四筆獨立 `AUTHORITY_GRANT` Work／Authorization／AuthorizationUse 建 due schedules；撤回使用正式 `revoke_approval`。scope case 透過 authority 的當前 payload 漂移觸發 `preview_recheck`；cross-tenant case 將 Work 的授權 ref 指向另一 tenant。 | 修正版預期四筆均由 `run_due_schedules` 回 `BLOCK`，零 connector call／attempt／lease，`operation_schedule` 留 `SCHEDULED`，每個 authorization 的既有 `AuthorizationUse` 仍只一筆，並有 `execution.schedule_blocked`。這直接覆蓋舊 gate 未使用 shared covers/recheck 的缺口。 | 同上 PG pytest 已收集但 2 skipped；由 hosted `db-repository-tests` 對候選 SHA 實跑。 | 本機沒有 `DATABASE_URL`／`ENG02_ADMIN_DATABASE_URL`，不能把收集或 skip 稱為 PostgreSQL 通過；撤回或到期無法 resume，暫停→恢復原操作鍵的正向案例仍由前列負責。 |

此修正承接原卡 `FV1-UI-MERCHANT` 的執行層缺口，不包含其持續規則預覽、暫停、撤回 UI 或外部驗收。`evaluate_due_schedules` 使用唯讀 `lock_rows=False` 路徑，透過 `AuthorizationService.is_execution_authorization_effective` 與實際派送的 `mark_dispatched` 共用 approval/grant 的有效性判定；查詢不建立 AuthorizationUse、不扣用量也不寫授權紀錄。

| 驗收觸發 | 實作與可重跑證據 | 本機結果與限制 |
| --- | --- | --- |
| 中間一筆在閘道通過後才被拒絕 | `ExecutionWorker.dispatch_task` 將 `AuthorizationError` 限縮於授權記錄／claim savepoint；回滾後只寫該 Work 的 `execution.schedule_blocked` 並回 `BLOCKED_AUTHORIZATION`。`tests/full_v1/execution/test_schedule_authorization_isolation.py` 以三個不同 Work／授權替身驗證兩筆繼續派送，中間一筆零 attempt、零 lease、零渠道寫入，且直接派送及非授權例外仍拋出。 | `/tmp/venv/bin/python -m pytest -q tests/full_v1/execution tests/full_v1/authorization tests/authorization_service_test.py`：217 passed。外部渠道為 `OtaDelayedPublicationMock`。 |
| 持續規則生命週期與範圍 | PG 案例使用正式 `pause_standing_rule`／`resume_standing_rule` 與 `revoke_approval`；三筆暫停案例驗證晚到拒絕與原鍵恢復，另四筆 due schedules 驗證撤回、到期、scope 漂移、cross-tenant ref 均在閘道拒絕。所有拒絕均核對零渠道／attempt／lease、`SCHEDULED` 狀態、事件，且既有 `AuthorizationUse` 不增。 | 本 VM 未提供 PostgreSQL 連線，兩個案例由 pytest 收集後 skip；待同 SHA hosted `db-repository-tests` 實跑，不能宣稱 PG 已通過。 |

## 驗收與證據對照表

| 驗收項 / V1-AT | 原始碼依據與修改位置 | 舊版問題 → 修正後行為 | 命令、結果與證據位置 | 未驗項與具體限制 |
|---|---|---|---|---|
| 工作台重啟可讀回同一 Work、決策、任務、嘗試與證據（V1-AT-055、UI-03） | `services/workbench/repository.py::PostgresWorkbenchRepository`；`services/workbench/service.py::WorkbenchService`（強制明確注入 `repository`，省略或 `None` 皆拋 `TypeError`）；`services/authorization/canonical_json.py`（`canonicalization_version=travel-canonical-json-v1`、payload hash 帶 `travel-approval-v1` 前綴）；`db/repository/work_repository.py`；`db/repository/execution_repository.py` | 舊版使用記憶體 `WorkbenchRepository` 與自製 tick；新版所有讀寫（含 proposal draft、decision、authorization、attempt、observation、evidence、outbox）落盤 PostgreSQL，重啟新建 `WorkbenchService` 可讀回同一狀態並修補詳情 `missing_fields` 一致性 | 本機：`/tmp/v/bin/python -m pytest tests/workbench_service_test.py tests/full_v1_application_views/test_work_view_consistency.py -v`（38 passed, 2 subtests）；PG 測試：`tests/db/full_v1_execution/test_workbench_persistence_and_auth.py::test_workbench_restart_persistence_fv1_auth_and_io_outside_tx`（本機略過） | 本機 VM 無 PostgreSQL 執行個體，PG 測試待 hosted CI `db-repository-tests` 執行驗證 |
| FV1-AUTH 整合與撤權隔離（V1-AT-046） | `services/workbench/service.py::request_decision_with_nonce`/`submit_decision`；`PostgresWorkbenchRepository::approve_decision_and_start_execution`；`services/execution/worker.py::PostgresExecutionStorage.mark_dispatched_authorization` | 舊版只消費自身 `DecisionRequest`，且直接實例化 `PostgresExecutionStorage` 時可能略過派送前重查；新版於同一短交易寫入 `ApprovalRecord`、`ExecutionAuthorization`、`AuthorizationUse`，`mark_dispatched_authorization` 無論是否注入 factory 皆透過 `AuthorizationService.mark_dispatched` 強制重查授權與 `owner_revision`；撤權後阻止未送出子項，已送出仍可查核 | PG 測試：`tests/db/full_v1_execution/test_workbench_persistence_and_auth.py::test_revoking_approval_blocks_unsent_dispatch_while_sent_task_reconciles` | 同上（待 hosted CI `db-repository-tests`） |
| 原子接手、交還重讀與多執行者單一副作用（V1-AT-033、034、049、J-11、SD-W-04/05） | `services/execution/engine.py::take_over_work`/`assert_ai_reply_allowed`/`return_work_to_ai`/`aggregate_work`；`services/execution/worker.py::ExecutionWorker.dispatch_task`/`_commit_observation`；`db/repository/execution_repository.py::claim_unsent_task_for_dispatch` | 接手同交易寫入 `REPLY` + `EXECUTION` 並原子增加 `owner_revision`、取消未送出任務及對應排程、保留 `waiting_external.responsible` 為新接手人、拒絕過期 AI 回覆與派送；交還於交易外重讀來源，保留人工修改並標示衝突；競爭執行者以原子 lease/fence 保證僅一次外部寫入，過期 fence 不可覆寫狀態 | 本機：`/tmp/v/bin/python -m pytest tests/full_v1/execution/test_execution_worker_and_lifecycle.py -v`（8 passed）；PG 測試：`tests/db/full_v1_execution/test_takeover_return_and_concurrency.py` | PG 多執行緒實測待 hosted CI `db-repository-tests` |
| UNKNOWN 只查核、PENDING 保留等待、inbox 去重/衝突/亂序/矛盾、排程重驗（V1-AT-028、032、045、046、057） | `services/execution/policy.py::next_step`/`classify_event`/`revalidate_schedule`；`services/execution/engine.py::process_inbound_event`/`evaluate_due_schedules`/`_default_schedule_auth_check`/`_default_capability_check`/`check_overdue_deadlines`；`services/authorization/service.py::is_execution_authorization_reference_effective`；`services/execution/worker.py::ExecutionWorker.run_due_schedules`/`_commit_observation`；`db/repository/outbox_inbox_repository.py` | `UNKNOWN` 與過期租約只進唯讀 `reconcile_task`（依 `reason_code` 紀錄 `CONNECTION_RESET`/`TIMEOUT`/`PARSE_ERROR` 觀察值），逾期建立冪等 `Escalation` 不轉 `FAILED`；重複 inbox 事件 ACK、hash 衝突隔離、舊序號略過、終態矛盾建 `Escalation` 不覆寫原證據；排程唯讀閘道與實際派送共用授權服務的 approval/grant 有效性判定，包含持續規則暫停、撤回、到期和 approver 權限；若閘道後才失效，僅該筆在 savepoint 回滾後記 `execution.schedule_blocked`，不建立 lease、attempt 或供應商寫入，批次繼續處理其餘到期項；仍重驗批准內容 hash、`owner_revision`、`capability_evidence` 四維能力與 `source_version` | 本機：`/tmp/venv/bin/python -m pytest -q tests/full_v1/execution tests/full_v1/authorization tests/authorization_service_test.py`（217 passed）；單元隔離：`tests/full_v1/execution/test_schedule_authorization_isolation.py` | PostgreSQL `operation_schedule`/持續規則整合案例需 hosted CI `db-repository-tests`；未執行真實供應商 |
| 停止只阻未送、部分成功不結案、缺證據或必要通知未送達不得完成（V1-AT-029、030、035、049、J-15/16） | `services/execution/policy.py::aggregate_children`/`plan_stop`/`work_status_after_stop`；`services/execution/engine.py::stop_work`/`aggregate_work`；`db/repository/execution_repository.py::cancel_unsent_task`；`db/repository/work_repository.py::list_outstanding_obligations` | `stop_work` 以單一條件寫入競爭取消未送出項及排程，已送出（含 `EXECUTING`/`VERIFYING`）於 `stopped=True` 彙整維持 `WAITING_EXTERNAL` 待查核；任一必要子項失敗且有成功項時為 `PARTIAL`；缺少 `CompletionEvidence` 停在 `VERIFYING`；必要 `notification_condition` 未 `DELIVERED` 阻擋 `COMPLETED` | 本機：`/tmp/v/bin/python -m pytest tests/full_v1/execution/ -v`（32 passed）；PG 測試：`tests/db/full_v1_execution/test_stop_and_aggregate.py`、`test_dispatch_restart_and_fencing.py` | PG 實測待 hosted CI `db-repository-tests` |
| 不再進入舊 tick 或記憶體路徑，外部 I/O 不佔用長資料庫交易 | 已徹底移除 `WorkbenchService.advance_execution`、`services/workbench/repository.py` 的 `__getattr__` 相容入口，以及 `services/workbench/service.py` 的 `_called_from_tests` 測試框架偵測、替身匯入與隱性建構（無論正式或測試環境皆須明確注入 `repository`）；`ExecutionWorker` 嚴格切分 TX1 -> 外部 I/O -> TX2 | `git grep -n -E 'advance_execution\|__getattr__\|tests\.\|InMemoryWorkbenchRepository\|_called_from_tests\|inspect\.currentframe' services/workbench/ services/execution/ db/repository/` 0 筆；`WorkbenchService()` 於 pytest 脈絡亦拋 `TypeError`；`tests/full_v1_application_views/test_work_view_consistency.py` 改為明確注入並全數通過 | 本機非 DB 全套（`1209 passed, 172 subtests passed`）、工作台/視圖/執行層（`70 passed, 2 subtests passed`）、`validate_repository.py`、`eng09_preflight.py`、`check_secret_hygiene.py`、`node tests/workbench_frontend_test.cjs`（11/11）、`node tests/prototype-regression.cjs`（18/18）均通過 | `tests/db/full_v1_execution/`（10 skipped）與 `tests/db/`（21 passed, 266 skipped）因本機 VM 無 PostgreSQL 16，待 hosted CI `db-repository-tests` 驗證 |

## 本輪修正與合併紀錄（接手 PR #105 / `8a0ee18` 後續修）

### 1. 分支與 `origin/dev` 合併核對

- 本機原 HEAD `5032a89eed6b7f06ed80af48afef21ed515cf4c4`（乾淨工作樹）已包含 PR #105 遠端候選 `8a0ee18f54266c45737e0cc856fd96a95815e065` 並曾合併 `origin/dev@dec6405`。
- 正常 `git fetch origin` 後以 `git merge origin/dev --no-edit` 合入最新 `origin/dev@d18de64ef82e1fc88afe15a9f0169cca72376959`（含 #112、#113、#114），合併提交為 `972eced2618a8f3bd6ba94269933dcc544ec9204`，**0 衝突**；未重設、未 rebase、未強推。

### 2. 退修項目驗證表（依 §0.7）

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
|---|---|---|---|---|
| 移除 `__getattr__` 相容入口、測試框架偵測與隱性建構 | `services/workbench/repository.py`（刪除 `__getattr__`）；`services/workbench/service.py`（刪除 `inspect`、`Path`、`_called_from_tests`、替身匯入與預設 `None` 回退）；`specs/workbench/README.md` | 舊版（`972eced`）：`hasattr(services.workbench.repository, "__getattr__")` 為 `True` 且 `r.WorkbenchRepository` 解析為 `InMemoryWorkbenchRepository`；pytest 內呼叫無參數 `WorkbenchService()` 仍成功通過 `test_work_view_consistency.py`（3 passed）。修正版：`hasattr(wb_repo, "__getattr__")` 與 `hasattr(wb_svc, "_called_from_tests")` 皆 `False`，`getattr(wb_repo, "WorkbenchRepository")` 拋 `AttributeError`；無參數 `WorkbenchService()` 在改寫前使 `test_work_view_consistency.py` 3 項皆失敗（`TypeError`），新回歸在 pytest 與 unittest 內驗證拋 `TypeError` | `git grep -n -E 'advance_execution\|__getattr__\|tests\.\|InMemoryWorkbenchRepository\|_called_from_tests\|inspect\.currentframe' services/workbench/ services/execution/ db/repository/`（exit 0，0 matches）；`ExplicitRepositoryRequirement`（2 tests OK）；`test_requires_explicit_repository_even_in_pytest` PASSED | `services/authorization/repository.py` 的 `__getattr__` 屬 FV1-AUTH 範圍，不在本卡 `write_scopes`，未動 |
| 應用視圖測試改為明確注入 | `tests/full_v1_application_views/test_work_view_consistency.py`（新增 `_new_service()` 明確注入 `InMemoryWorkbenchRepository` 取代 3 處無參數 `WorkbenchService()`，新增 `test_requires_explicit_repository_even_in_pytest`）；`tests/workbench_service_test.py`（新增 `ExplicitRepositoryRequirement`） | 舊版依賴 `WorkbenchService()` 在 `tests/` 脈絡隱性建立記憶體儲存；修正版 3 處視圖建構皆比照 `tests/workbench_service_test.py` 明確注入並通過測試 | `/tmp/v/bin/python -m pytest tests/full_v1_application_views/test_work_view_consistency.py tests/workbench_service_test.py -v`（exit 0，38 passed, 2 subtests）；`PYTHONPATH=. /tmp/v/bin/python tests/full_v1_application_views/test_work_view_consistency.py`（exit 0）；`python3 -m unittest tests.workbench_service_test -v`（exit 0，34 tests OK） | 記憶體儲存層僅驗證工作台視圖一致性邏輯；真實 PG 讀寫仍依賴下欄 DB 測試 |
| 工作台、執行層、靜態檢查與 PG 測試實跑/略過紀錄 | `services/execution/`、`services/workbench/`、`db/repository/`、`tests/full_v1/execution/`、`tests/db/full_v1_execution/` | 全部非 DB 測試與靜態檢查於最新合併基底重跑通過 | 實跑通過：`/tmp/v/bin/python -m pytest tests/workbench_service_test.py tests/full_v1_application_views/test_work_view_consistency.py tests/full_v1/execution/ -v`（exit 0，70 passed, 2 subtests）；`/tmp/v/bin/python -m pytest tests --ignore=tests/db -q`（exit 0，1209 passed, 172 subtests）；`python3 scripts/validate_repository.py`（exit 0）；`python3 scripts/eng09_preflight.py --env-file .env.example --example`（exit 0）；`python3 scripts/check_secret_hygiene.py`（exit 0）；`node tests/workbench_frontend_test.cjs`（exit 0，11/11）；`node tests/prototype-regression.cjs`（exit 0，18/18） | 略過：`/tmp/v/bin/python -m pytest tests/db/full_v1_execution/ -v`（exit 0，10 skipped）；`/tmp/v/bin/python -m pytest tests/db/ -q`（exit 0，21 passed, 266 skipped）。原因：本機 VM 未啟動 PostgreSQL 16（`ENG02_ADMIN_DATABASE_URL`/`DATABASE_URL` 未設定），待 PR #105 更新候選後由 hosted CI `db-repository-tests` 執行並核對結果 |

## 2026-12-20 接手查核、隔離 PostgreSQL 16.2 實跑補驗與 `write_scopes` 擴權阻塞紀錄

### 1. 分支、祖先與 `origin/dev` 合併核對

- 自隔離 worktree 切換至 `antigravity2/fv1-execution`（原 `c90544827d1c4979a3274ee8a1d00826b0063edb`），未使用或修改較舊之 `antigravity/fv1-execution`。
- 核對 `origin/antigravity2/fv1-execution` 與 PR #105 head 皆為 `8a0ee18f54266c45737e0cc856fd96a95815e065`，且 `git merge-base --is-ancestor 8a0ee18f54266c45737e0cc856fd96a95815e065 c90544827d1c4979a3274ee8a1d00826b0063edb` 通過。
- `git fetch origin` 後執行正常 `git merge origin/dev --no-edit`，合入 `origin/dev@e525edeb393da7d76b334586b340cbfa4fd2e0ac`，合併提交為 `c49689dcae03de53b06af05d1f10a92c7be4d03e`（**0 衝突**；未 rebase、未 reset、未 amend、未強推）。

### 2. 驗證對照表（依 §0.7）

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版問題／狀態 → 本輪結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| 正式呼叫端與舊路徑查核 | `services/workbench/`、`services/execution/`、`db/repository/` | 正式套件無 `__getattr__`、無隱性替身、無 `advance_execution` 呼叫（僅 `PostgresWorkbenchRepository` 與說明註解） | `git grep -n -E 'advance_execution\|__getattr__\|tests\.\|InMemoryWorkbenchRepository\|_called_from_tests\|inspect\.currentframe\|WorkbenchRepository' services/workbench/ services/execution/ db/repository/`（exit 0，僅 `PostgresWorkbenchRepository` 註解/定義） | 範圍外三支 `tests/full_v1_application_views/` 測試檔仍呼叫舊入口，見下欄阻塞項 |
| 隔離 PostgreSQL 16.2 原 10 項案例實跑 | `tests/db/full_v1_execution/` 全 5 檔（原 10 項案例） | 前輪 VM 未啟 PG（10 skipped）→ 本輪使用可攜式 PostgreSQL 16.2（`/tmp/scope-pg/pgserver/pginstall/bin`，私有 Unix socket `listen_addresses=''`）與正式遷移/`eng02_test_app_user`（`app_role`）實跑全綠，退出後已停止並刪除暫存目錄 | `/tmp/v/bin/python -m pytest tests/db/full_v1_execution/ -v`（exit 0，`10 passed, 35 warnings in 5.80s`） | 未連正式供應商或執行真實外部訂單／通知 |
| 隔離 PostgreSQL 16.2 補驗 2 項端到端案例與非 TCP `tests/db` 完整回歸 | `tests/db/full_v1_execution/test_workbench_persistence_and_auth.py::test_unknown_reconcile_without_resend_and_pending_takeover_responsible_across_restart`；`tests/db/full_v1_execution/test_stop_and_aggregate.py::test_stop_blocks_worker_dispatch_for_cancelled_while_reconciling_sent_in_pg` | 補驗 UNKNOWN 重啟後 `dispatch_task` 只查核不重送、PENDING 接手保留責任跨重啟與交易外 `return_to_ai`、停止阻擋未送出 `PARTNER`（`ALREADY_CANCELLED`）且已送出 `WEB` 查核完成後彙整為 `PARTIAL`（不誤報 `COMPLETED`） | `/tmp/v/bin/python -m pytest tests/db/full_v1_execution/ -v`（exit 0，`12 passed, 66 warnings in 9.10s`）；`/tmp/v/bin/python -m pytest -q tests/db --ignore=tests/db/full_v1_integration --ignore=tests/db/full_v1_recovery`（exit 0，`678 passed, 66 warnings in 115.16s`） | `tests/db/full_v1_integration` 與 `tests/db/full_v1_recovery` 限制 TCP `localhost`/`127.0.0.1`，待 push 後由 hosted `db-repository-tests` 覆蓋 |
| 本卡範圍非 DB、全倉非 DB（排除範圍外三檔）、靜態與前端檢查 | `tests/workbench_service_test.py`、`tests/full_v1_application_views/test_work_view_consistency.py`、`tests/full_v1/execution/` 及倉儲驗證腳本 | 全數通過 | `/tmp/v/bin/python -m pytest tests/workbench_service_test.py tests/full_v1_application_views/test_work_view_consistency.py tests/full_v1/execution/ -v`（exit 0，`70 passed, 2 subtests passed`）；`/tmp/v/bin/python -m pytest tests --ignore=tests/db --ignore=tests/full_v1_application_views/test_external_result_consistency.py --ignore=tests/full_v1_application_views/test_terminal_failure_consistency.py --ignore=tests/full_v1_application_views/test_decision_rejection_isolation.py -q`（exit 0，`2851 passed, 259 subtests passed`）；`validate_repository.py`、`eng09_preflight.py`、`check_secret_hygiene.py`、`node tests/workbench_frontend_test.cjs`（11/11）、`node tests/prototype-regression.cjs`（18/18）、`git diff --check origin/dev...HEAD` 均 exit 0 | 範圍外三檔失敗原因見下欄 |
| **阻塞項**：`origin/dev` 帶入三檔範圍外測試仍依賴舊入口 | `tests/full_v1_application_views/test_decision_rejection_isolation.py`（`FV1-APP-DEV-4` #228，已 `done`）；`tests/full_v1_application_views/test_terminal_failure_consistency.py`（`FV1-APP-DEV-3` #225，已 `done`）；`tests/full_v1_application_views/test_external_result_consistency.py`（`FV1-APP-DEV-2` #190，已 `done`） | `test_decision_rejection_isolation.py` 與 `test_terminal_failure_consistency.py` 匯入已移除的 `services.workbench.repository.WorkbenchRepository`（`ImportError`；後者另呼叫 `advance_execution`、`get_task_context` 及舊版 `failure["reason"]` 字串）；`test_external_result_consistency.py` 呼叫無 `repository` 的 `WorkbenchService(connector=connector)`（3 項 `TypeError`）與 `advance_execution` | `/tmp/v/bin/python -m pytest tests/full_v1_application_views/ -v`（2 collection errors：`ImportError: cannot import name 'WorkbenchRepository'`）；`/tmp/v/bin/python -m pytest tests/full_v1_application_views/test_external_result_consistency.py -v`（3 failed：`TypeError: WorkbenchService.__init__() missing 1 required positional argument: 'repository'`） | 三檔已於下節擴充 `write_scopes` 後遷移完成 |

## 2026-12-20 擴權遷移三支 application views 測試與最終驗證紀錄

接續 `antigravity2/fv1-execution`（`845883946636b21d5f0f65ceef852bfd625a50bd`），確認包含 PR #105 遠端 `8a0ee18f54266c45737e0cc856fd96a95815e065`、保存提交 `c90544827d1c4979a3274ee8a1d00826b0063edb`、合併提交 `c49689dcae03de53b06af05d1f10a92c7be4d03e` 與最新 `origin/dev@e525edeb393da7d76b334586b340cbfa4fd2e0ac`；無重設、無 rebase、無強推，未新增任何相容層或隱性替身。

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現（`8458839`）→ 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| `test_decision_rejection_isolation.py` 遷移 | `tests/full_v1_application_views/test_decision_rejection_isolation.py` | 舊版：exit 2，`ImportError: cannot import name 'WorkbenchRepository'` → 改用 `InMemoryWorkbenchRepository` 明確注入、`monkeypatch.setattr` spy `submit_publication`/`reconcile`（避免 `Mock(wraps=...)` 遮蔽 `_account_id` 造成 canonical encoding 失敗）、UTC `+00:00` 到期比對與正式 `manifest_items` 任務快照斷言，保留過期／雜湊不符／跨租戶拒絕與合法批准重播隔離；修正版 5/5 passed | `/tmp/v/bin/python -m pytest tests/full_v1_application_views/test_decision_rejection_isolation.py -v`（舊版 exit 2）；全套 `tests/full_v1_application_views/`（exit 0，`14 passed, 181 warnings in 5.22s`） | 僅模擬外部渠道邊界 |
| `test_external_result_consistency.py` 遷移 | `tests/full_v1_application_views/test_external_result_consistency.py` | 舊版：exit 1，3 failed，`TypeError: WorkbenchService.__init__() missing 1 required positional argument: 'repository'` → 明確注入 `InMemoryWorkbenchRepository`、`CountingChannel.submit_publication` 支援 `simulate_response_lost` 關鍵字參數、4 處 `advance_execution` 改為 `run_worker_tick`，保留 `KNOWN_PENDING`/`RESULT_UNKNOWN` 與兩渠道均查證才完成及跨租戶隔離斷言；修正版 3/3 passed | `/tmp/v/bin/python -m pytest tests/full_v1_application_views/test_external_result_consistency.py -v`（舊版 exit 1）；全套 `tests/full_v1_application_views/`（exit 0，`14 passed, 181 warnings in 5.22s`） | 僅模擬外部渠道邊界 |
| `test_terminal_failure_consistency.py` 遷移 | `tests/full_v1_application_views/test_terminal_failure_consistency.py` | 舊版：exit 2，`ImportError: cannot import name 'WorkbenchRepository'` → 明確注入 `InMemoryWorkbenchRepository`、4 處 `advance_execution` 改為 `run_worker_tick`、移除 `get_task_context` 改從 `get_work_status()["attempts"]`/`completion_evidence` 查核 `external_ref` 與 `evidence_ref`、對齊 `+00:00` 時間戳與 `PARTNER`/`WEB` 分項失敗原因，保留 `PARTIAL`/`FAILED` 與終態重跑拒絕；修正版 2/2 passed | `/tmp/v/bin/python -m pytest tests/full_v1_application_views/test_terminal_failure_consistency.py -v`（舊版 exit 2）；全套 `tests/full_v1_application_views/`（exit 0，`14 passed, 181 warnings in 5.22s`） | 僅模擬外部渠道審核 |
| 全倉非 DB、本卡範圍與靜態／前端檢查 | `tests/workbench_service_test.py`、`tests/full_v1/execution/`、`tests/full_v1_application_views/`、倉儲靜態腳本與前端回歸 | 不再排除任何 `application_views` 測試檔，全數通過 | `/tmp/v/bin/python -m pytest tests/workbench_service_test.py tests/full_v1/execution/ -v`（exit 0，`66 passed, 293 warnings, 2 subtests passed in 8.36s`）；`/tmp/v/bin/python -m pytest tests --ignore=tests/db -q`（exit 0，`2861 passed, 526 warnings, 259 subtests passed in 45.99s`）；`python3 scripts/validate_repository.py`（exit 0）；`python3 scripts/eng09_preflight.py --env-file .env.example --example`（exit 0）；`python3 scripts/check_secret_hygiene.py`（exit 0）；`node tests/workbench_frontend_test.cjs`（exit 0，11/11）；`node tests/prototype-regression.cjs`（exit 0，18/18）；`git diff --check origin/dev...HEAD`（exit 0） | 略過項見下欄；未執行真實供應商訂單／通知 |
| 正式入口與測試舊引用搜尋 | `services/workbench/`、`services/execution/`、`db/repository/`、`tests/full_v1_application_views/` | 正式套件僅剩 `PostgresWorkbenchRepository` 定義／註解／型別提示（無 `__getattr__`、無 `advance_execution`、無記憶體替身）；`tests/full_v1_application_views/` 無 `WorkbenchRepository`/`advance_execution`/`get_task_context` 殘留 | `git grep -n -E 'advance_execution\|__getattr__\|InMemoryWorkbenchRepository\|_called_from_tests\|inspect\.currentframe\|WorkbenchRepository' services/workbench/ services/execution/ db/repository/`（exit 0，僅 5 處 `PostgresWorkbenchRepository`）；`git grep -n -E '\bWorkbenchRepository\b\|advance_execution\|get_task_context' tests/full_v1_application_views/`（0 matches） | 無 |
| 隔離 PostgreSQL 16.2 原 12 項與非 TCP DB 回歸 | `tests/db/full_v1_execution/` 全 5 檔（12 項）與非 TCP `tests/db` | 使用可攜式 PostgreSQL 16.2（私有 Unix socket `listen_addresses=''`）與正式遷移／`eng02_test_app_user`（`app_role`）實跑全綠，退出後已自動停止並刪除暫存目錄 | `/tmp/v/bin/python -m pytest tests/db/full_v1_execution/ -v`（exit 0，`12 passed, 66 warnings in 9.06s`）；`/tmp/v/bin/python -m pytest -q tests/db --ignore=tests/db/full_v1_integration --ignore=tests/db/full_v1_recovery`（exit 0，`678 passed, 66 warnings in 117.33s`） | **略過**：`tests/db/full_v1_integration` 與 `tests/db/full_v1_recovery` 限制 TCP `localhost`/`127.0.0.1`，待推送 PR #105 後由 hosted CI `db-repository-tests` 覆蓋並取得同版收據 |

## 2026-12-20 獨審退修修復與驗證紀錄（基於 `8436ca6248b22ce140c3604510edc43b4a4c40bb` / PR #105）

本輪切回 `antigravity2/fv1-execution`（`8436ca6248b22ce140c3604510edc43b4a4c40bb`，與遠端一致；未 rebase/reset/amend/強推；`origin/dev@f7b8331` 僅異動 `docs/operations/full-v1-recovery.md` 與 `tests/db/full_v1_recovery/`，與本卡 `write_scopes` 無交集）。所有修改嚴格限於 `write_scopes` 內，未修改 `db/repository/case_repository.py` 與 `db/repository/full_v1/__init__.py`。

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現（`8436ca6`）→ 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| Finding 1：未到期即送出／排程重驗 TOCTOU | `db/repository/execution_repository.py::claim_unsent_task_for_dispatch`（同 SQL 強制 `next_run_at <= as_of` 與 `operation_schedule` 為 `SCHEDULED`、`due_at <= as_of` 且 `source_version` 為最新有效確認版）；`services/execution/engine.py::validate_dispatch_preconditions`；`services/execution/worker.py::ExecutionWorker.dispatch_task`/`tick_work`/`run_due_schedules`（改於共用 TX1 內一次完成到期、最新來源、授權、能力、記派送與 claim，savepoint 回滾防殘留；`run_due_schedules` 先取候選清單再逐筆進共用 TX1；已送出永遠走 `RECONCILE`）；`tests/full_v1/execution/memory.py` | 舊版（`8436ca6`）：以 `_setup_approved_work(("WEB",))` 將唯一 ACTION `next_run_at` 設為 `2099-01-01T00:00:00+00:00` 並呼叫 `svc.run_worker_tick(TENANT, w["id"], "2026-12-17T01:00:00Z")`，實測 `AssertionError: expected 0 calls, got 1 (NEW->WAITING)`（exit 1，`next_run_at` 被覆寫為 `2026-12-17T01:01:00+00:00`）。修正版：單元回歸 `test_undue_next_run_at_not_dispatched_until_due` 與 `test_undue_schedule_and_stale_source_blocked_on_regular_tick_while_sent_reconciles` 全過；隔離 PG 16.2 新增 `test_dispatch_gate_blocks_undue_and_post_revalidation_source_change_across_entrypoints_in_pg` 驗證 `next_run_at` 未到期、`operation_schedule.due_at` 未到期、`evaluate_due_schedules` 後改版（TOCTOU）在 `claim_unsent_task_for_dispatch` / `dispatch_task` / `run_worker_tick` / `run_due_schedules` 全數攔截（0 次外部送出、維持 `NEW`），已送出項仍只唯讀 `RECONCILE`，切至最新 `ACTIVE` 且到期後才合法派送並查核完成 | 單元：`/tmp/v/bin/python -B -m pytest -p no:cacheprovider -v tests/workbench_service_test.py tests/full_v1/execution tests/full_v1_application_views`（exit 0，`83 passed, 501 warnings, 2 subtests passed`）；隔離 PG 16.2：`/tmp/v/bin/python -B -m pytest -p no:cacheprovider -v tests/db/full_v1_execution/`（exit 0，`15 passed, 146 warnings`） | 外部渠道仍為 `OtaDelayedPublicationMock`（含 `MockAccount`）模擬邊界；未測真實供應商 |
| Finding 2：缺授權／缺能力證據 fail-open 與跨帳號能力放行 | `services/execution/engine.py::_extract_scoped_ref_id`/`_default_schedule_auth_check`（缺 `execution_authorization_id`、跨租戶、無效 UUID、缺 `approval_refs`/`grant_refs`、過期、撤回、policy/hash/scope 不符一律 fail-closed）、`_resolve_target_account_id`/`_default_capability_check`（嚴格依 `tenant_id + account_id + operation + environment + contract_version + checked_at <= as_of` 及選填 `api_product_version` 核對，缺目標帳號/版本/證據或 `PRODUCTION` 未啟用一律回 `False`）、`validate_dispatch_preconditions`（持 `approval_repository.lock_authority` 交易鎖並重讀 task/work，與 `AuthorizationService` 同鎖序）；`services/execution/worker.py::PostgresExecutionStorage.mark_dispatched_authorization`（移除缺授權靜默 `return`，改拋 `unverified_approval_rejected`）；`tests/full_v1/execution/memory.py` | 舊版（`8436ca6`，隔離 PG 16.2 probe）：`missing_auth_check=(True, True), mark_dispatched_return=None, missing_cap=True, accA_withdrawn_with_accB_granted=True`。修正版：單元回歸 `test_missing_auth_or_capability_and_cross_account_evidence_block_dispatch` 通過；隔離 PG 16.2 升級 `tests/db/full_v1_execution/` 全數測試為真實 Full V1 store（`operating_organization` + `store_membership` + `source_account` + `MockAccount` + `full_v1.record_capability`），並於 `test_inbox_schedule_and_obligations.py::test_capability_account_version_and_missing_evidence_fail_closed_to_worker_boundary` 驗證缺授權、缺證據、他版 `GRANTED`、雙帳號（A `WITHDRAWN` 且 B 較新 `GRANTED` 時 A 於 `evaluate_due_schedules`/`run_due_schedules`/`dispatch_task`/`run_worker_tick` 全阻擋、B 合法派送並查核完成、A 補較新 `GRANTED` 後才合法派送）至實際 `ExecutionWorker` 邊界 | 同上（單元 83 passed；PG 16.2 `tests/db/full_v1_execution/` 15 passed）；測試輔助：`tests/db/full_v1_execution/_helpers.py` | 僅涵蓋 `TEST` 環境模擬帳號與真實 PostgreSQL 16.2 正式 schema/RLS，未執行真實 `PRODUCTION` 授權與供應商 API |
| Finding 3：`return_work_to_ai` TX2 無鎖讀取與無條件覆蓋 | `services/execution/engine.py::return_work_to_ai`（TX2 內改以 `SELECT owner_revision FROM case_record WHERE tenant_id = %s AND id = %s FOR UPDATE` 鎖定列再比對 `takeover_rev`，並以 `UPDATE case_record ... WHERE tenant_id = %s AND id = %s AND owner_revision = %s RETURNING owner_revision` 原子條件更新；若為 Full V1 store 同交易寫入 `ownership` 的 `REPLY` 與 `EXECUTION` 列；任一步驟不符即拋 `VersionConflict` 回滾，不寫 `work.returned_to_ai` 事件或 outbox） | 舊版（`8436ca6`，隔離 PG 16.2 雙連線 probe）：連線 2 持有 `human2` 接手未提交時，`return_work_to_ai` TX2 無鎖讀到 `owner_revision=1` 後阻塞於無條件 `UPDATE`，連線 2 提交（`owner_revision=2`）後醒來覆寫成 `owner_revision=3`、`AI_AGENT` 並寫入 1 筆 `work.returned_to_ai`（`return_rev=3, err=None, final_owner_rev=3, final_owner=AI_AGENT, returned_events=1`）。修正版：`test_return_to_ai_concurrent_human_takeover_conflicts_and_writes_no_event` 透過 `pg_stat_activity` 確認 TX2 進入 `case_record` 列鎖等待後提交 `human2`，驗證舊交還拋 `VersionConflict`、`case_record` 維持 `owner_revision=2` 與 `human2`、`ownership` 無 `owner_revision=3`/`AI_AGENT`、`work_event` 與 `outbox_event` 之 `work.returned_to_ai` 皆為 0 筆 | 隔離 PG 16.2：`/tmp/v/bin/python -B -m pytest -p no:cacheprovider -v tests/db/full_v1_execution/`（exit 0，`15 passed, 146 warnings`） | `db/repository/case_repository.py` 與 `db/repository/full_v1/__init__.py` 不在本卡 `write_scopes`，未動 |
| 完整回歸、舊路徑查核與靜態／前端檢查 | `tests/`、`tests/db/`、`services/workbench/`、`services/execution/`、`db/repository/`、`tests/full_v1_application_views/` | 全倉非 DB、非 TCP 全套 DB、靜態驗證與前端回歸全數通過；正式套件僅保留 `PostgresWorkbenchRepository` 定義/型別/註解，無 `advance_execution`、`__getattr__` 或隱性記憶體建構 | `/tmp/v/bin/python -B -m pytest -p no:cacheprovider -q tests --ignore=tests/db`（exit 0，`2864 passed, 557 warnings, 259 subtests passed in 34.04s`）；隔離 PG 16.2 `/tmp/v/bin/python -B -m pytest -p no:cacheprovider -q tests/db --ignore=tests/db/full_v1_integration --ignore=tests/db/full_v1_recovery`（exit 0，`681 passed, 146 warnings in 65.00s`）；`python3 scripts/validate_repository.py`、`python3 scripts/eng09_preflight.py --env-file .env.example --example`、`python3 scripts/check_secret_hygiene.py`、`node tests/workbench_frontend_test.cjs`（11/11）、`node tests/prototype-regression.cjs`（18/18）、`git diff --check origin/dev...HEAD` 均 exit 0 | **略過**：`tests/db/full_v1_integration` 與 `tests/db/full_v1_recovery`（需 TCP localhost，待 push 更新 PR #105 後由 hosted CI `db-repository-tests` 覆蓋）；未啟動瀏覽器 E2E 或真實外部渠道 |

## 2026-12-20 獨審退修修復與驗證紀錄（基於 `77264aee28eac1a7ef62a9664b77b53e5f7cc9b9` / PR #105）

本輪切回 `antigravity2/fv1-execution`（`77264aee28eac1a7ef62a9664b77b53e5f7cc9b9`，與 PR #105 head 一致；未 rebase/reset/amend/強推）。所有修改嚴格限於 `write_scopes` 內。

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現（`77264aee`）→ 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| Finding 1：實際 connector 未綁批准帳號／環境／版本與重啟查核 | `services/execution/worker.py`（`ExecutionWorker.__init__` 新增選填 `connector_resolver`；新增 `_canonical_connector_env`、`_extract_snapshot_account_id`、`_extract_connector_identity`、`_validate_connector_binding`、`PostgresExecutionStorage.get_task_binding_context`；擴充 `get_reconciliation_context` 讀回 `bound_account_id`/`bound_environment`/`bound_contract_version`/`bound_api_product_version`；`dispatch_task` 與 `reconcile_task` 於消耗授權、claim 與取得 lease 前檢查綁定，不符即回 `action="BLOCK", outcome="CONNECTOR_MISMATCH"`；`dispatch_task` 不再將 `reconcile_task` 的 `BLOCK` 覆寫為 `RECONCILE`；claim 成功後同步寫入 `execution.dispatch_started` 至 `work_event` 供重啟查核驗證）；`tests/full_v1/execution/memory.py`（對齊 `get_task_binding_context` 與 `bound_*` 讀回） | 舊版（`77264aee`）：Codex 最小重現 probe（`_setup_approved_work(("WEB",))` + `MockAccount(TENANT, "account-B", NOW)`）實跑 `approved_account=mock-ota-account actual_account=account-B outcome=PENDING backend_len=1`（`AssertionError: expected 0 writes on account-B, got 1`，`EXIT_F1=1`）。修正版：同 probe 回 `action=BLOCK outcome=CONNECTOR_MISMATCH reasons=('CONNECTOR_ACCOUNT_MISMATCH', 'CONNECTOR_CONTRACT_VERSION_MISMATCH') backend_len=0`（`EXIT_F1=0`）；單元回歸 `test_connector_binding_rejects_mismatched_account_env_version_and_routes_correctly` 通過（含 `connector_resolver` 動態路由與重啟查核錯帳號/環境/契約版/API 版拒絕）；隔離 PG 16.2 `test_capability_account_version_and_missing_evidence_fail_closed_to_worker_boundary` 驗證 A `WITHDRAWN` / B `GRANTED` 時 `worker_a` 跑全租戶 `run_due_schedules` 與直接指定 `B` 皆被阻擋（0 寫入、0 查核、`execution_task` 仍為 `NEW` 且 `lease_holder`/`lease_fence_token`/`authorization_use_id` 為 `NULL`、0 attempt/dispatch event），`worker_b` 正常一次派送後 `worker_a` 與錯環境/錯契約版/錯 API 版重啟 worker 皆不得查核 `B`，同帳號/環境/版本重啟 `worker_b_restarted` 一次查核完成（`COMPLETED`、1 筆證據） | Probe（舊 `77264aee` exit 1 → 新版 exit 0）；單元：`/tmp/v/bin/python -B -m pytest -p no:cacheprovider -v tests/workbench_service_test.py tests/full_v1/execution tests/full_v1_application_views`（exit 0，`87 passed, 531 warnings, 2 subtests passed in 13.50s`）；隔離 PG 16.2：`/tmp/v/bin/python -B -m pytest -p no:cacheprovider -v tests/db/full_v1_execution/`（exit 0，`16 passed, 146 warnings in 13.33s`） | 外部渠道仍為 `OtaDelayedPublicationMock`（含 `MockAccount`）模擬邊界；未測真實供應商 |
| Finding 2：入站成功與 Work 彙整缺少 postcondition 查回證據也能結案 | `services/execution/policy.py`（新增 `LIVE_PUBLICATION_STATES`、`VALID_EVIDENCE_ENVIRONMENTS`、`normalize_evidence_environment`、`expected_evidence_type`、`PostconditionVerification`、`verify_completion_postcondition`、`verify_stored_completion_evidence`；`aggregate_children` 在未停止且僅餘 `VERIFYING` 時回 `VERIFYING`）；`services/execution/engine.py`（`process_inbound_event` 新增 `observed_sales_state`/`channel`/`listing_id`/`observed_payload` 並納入 `raw_hash`，於 `SUCCEEDED` 嚴格核對 postcondition，不符即回 `applied=False, classification="NEEDS_VERIFICATION"`、不建 `CompletionEvidence`、不以 `inbox:` 偽造 `external_ref`、不寫 `execution.inbound_event_applied` 以免污染 `source_sequence`；`aggregate_work` 與 `_sync_completion_conditions` 改為逐筆核對 `verify_stored_completion_evidence`）；`services/execution/worker.py::_commit_observation`（`Succeeded` 路徑改用同一 `verify_completion_postcondition`）；`tests/full_v1/execution/memory.py`（同步呼叫同一 `policy` 規則） | 舊版（`77264aee`）：probe 送入缺 `external_ref`／缺帳號／缺版號／缺上架狀態的 `CONFIRMED` 入站事件，實跑 `applied=True task_status=DONE work_status=COMPLETED ev_count=1 ev_ref=inbox:014566f1-5d82-4fa3-a94d-5e8d17f631b7 ev_account=None ev_rev=None`（`EXIT_F2=1`）。修正版：同 probe 回 `applied=False classification=NEEDS_VERIFICATION reasons=('MISSING_SOURCE_ACCOUNT', 'ENVIRONMENT_MISMATCH', 'MISSING_EXTERNAL_REF', 'MISSING_SOURCE_REVISION', 'MISSING_OR_INVALID_SALES_STATE') task_status=WAITING work_status=WAITING_EXTERNAL ev_count=0`（`EXIT_F2=0`）；單元回歸 `test_verify_completion_postcondition_and_stored_evidence_rules`、`test_inbox_dedupe_conflict_stale_and_contradiction`、`test_invalid_completion_evidence_keeps_work_verifying` 全過；隔離 PG 16.2 `test_inbox_dedupe_conflict_stale_and_contradiction_in_pg` 驗證缺值（含重播）、錯帳號（含高序號 99 不污染序號）、錯環境、錯版號、非上架狀態 `SUBMITTED` 皆保留 `UNKNOWN` 且 0 證據，僅合法讀回（帳號、`MOCK`、`ota-listing-1`、版號 `1`、`LIVE_VERIFIED`、`WEB`）才轉 `DONE` + 1 筆有效證據 + `COMPLETED`，並通過重播/衝突/亂序/矛盾；新增 `test_invalid_stored_completion_evidence_keeps_work_verifying_in_pg` 驗證錯帳號/錯版/`inbox:` 偽造證據使 `aggregate_work` 維持 `VERIFYING` 直到補齊合法證據 | Probe（舊 `77264aee` exit 1 → 新版 exit 0）；單元：`tests/workbench_service_test.py tests/full_v1/execution tests/full_v1_application_views`（exit 0，`87 passed, 531 warnings, 2 subtests passed`）；隔離 PG 16.2：`tests/db/full_v1_execution/`（exit 0，`16 passed, 146 warnings`） | `OtaDelayedPublicationMock` 未提供 `MockAccount` 時維持既有預設模擬帳號與 `sandbox` 行為；真實供應商讀回格式未測 |
| 完整回歸、靜態與前端檢查 | `tests/`、`tests/db/`、`services/execution/`、`specs/full_v1/execution/README.md` | 單元、全倉非 DB、隔離 PG 16.2 非 TCP 全套 `tests/db`、靜態驗證與前端回歸全數通過 | `/tmp/v/bin/python -B -m pytest -p no:cacheprovider -q tests --ignore=tests/db`（exit 0，`2868 passed, 587 warnings, 259 subtests passed in 35.52s`）；隔離 PG 16.2 `/tmp/v/bin/python -B -m pytest -p no:cacheprovider -q tests/db --ignore=tests/db/full_v1_integration --ignore=tests/db/full_v1_recovery`（exit 0，`682 passed, 146 warnings in 82.95s`）；`python3 scripts/validate_repository.py`、`python3 scripts/eng09_preflight.py --env-file .env.example --example`、`python3 scripts/check_secret_hygiene.py`、`node tests/workbench_frontend_test.cjs`（11/11）、`node tests/prototype-regression.cjs`（18/18）、`git diff --check origin/dev...HEAD` 均 exit 0 | **略過**：`tests/db/full_v1_integration` 與 `tests/db/full_v1_recovery`（需 TCP localhost，待 push 更新 PR #105 後由 hosted CI `db-repository-tests` 覆蓋）；未執行瀏覽器 E2E 或真實外部渠道 |

## 2026-12-20 獨審退修修復與驗證紀錄（基於 `011997a2e31bf74ca83691d50d7978d3646c3da1` / PR #105）

本輪切回 `antigravity2/fv1-execution`（`011997a2e31bf74ca83691d50d7978d3646c3da1`，與 PR #105 head 一致；保留上方 `77264aee → 011997a` 全部證據，未 rebase/reset/amend/強推）。所有修改嚴格限於 `write_scopes` 內。

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現（`011997a`）→ 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| Finding 1：移除 `ExecutionWorker` 未使用的 `dispatcher=`/`reconciler=` 替代 I/O 繞道入口 | `services/execution/worker.py::ExecutionWorker.__init__`（移除 `dispatcher`、`reconciler` 參數與屬性）；`ExecutionWorker._call_dispatch`/`_call_reconcile`（移除 callback 優先分支，強制傳入已通過 `_validate_connector_binding` 驗證的 `connector`，若為 `None` 拋 `RuntimeError`）；`tests/full_v1/execution/test_execution_worker_and_lifecycle.py`、`tests/db/full_v1_execution/test_inbox_schedule_and_obligations.py` | 舊版（`011997a`）Probe 1：以 `_setup_approved_work(("WEB",))` 建 `a` 與 `b=MockAccount(TENANT,"account-B",NOW)`，傳入 `dispatcher=lambda task,now: b.submit_publication(...)`，實得 `PROBE1: outcome=PENDING action=DISPATCH len_a=0 len_b=1`。修正版：同 Probe 1 拋 `TypeError(ExecutionWorker.__init__() got an unexpected keyword argument 'dispatcher') len_a=0 len_b=0`；單元與隔離 PG 16.2 回歸驗證 `dispatcher=`/`reconciler=` 皆立即 `TypeError`、`connector_resolver` 錯路由在派送與重啟查核前皆回 `action=BLOCK, outcome=CONNECTOR_MISMATCH`（`CONNECTOR_ACCOUNT_MISMATCH`），零 attempt、零外部 I/O、不消耗授權；全倉 `git grep -n -E '\bdispatcher=\|\breconciler=\|_dispatcher\|_reconciler' services/ tests/ db/` 0 筆 | Probe（舊 `011997a` 錯誤放行 → 新版 `TypeError`、exit 0）；單元：`tests/full_v1/execution/test_execution_worker_and_lifecycle.py::test_connector_binding_rejects_mismatched_account_env_version_and_routes_correctly`（89 passed）；PG 16.2：`tests/db/full_v1_execution/test_inbox_schedule_and_obligations.py::test_capability_account_version_and_missing_evidence_fail_closed_to_worker_boundary`（17 passed） | 外部渠道為 `OtaDelayedPublicationMock`（含 `MockAccount`）模擬邊界；未測真實供應商 |
| Finding 2：嚴格驗證 `external_ref`／`listing_id` 型別與內容（禁止物件/陣列/布林字串化） | `services/execution/policy.py`（移除 `_clean_str` 字串化，新增 `_strict_str`、`_clean_expected_revision`（排除 `bool`）、`_is_timestamp_present`（支援 PG `datetime` 與非空字串）、`validate_external_id`（拒絕非 `str`、空白/控制字元、`inbox:`、空物件/陣列/布林/null 字面值及無英數字符號）與 `_validate_identifier_str`；`verify_completion_postcondition` 檢查 `observed_payload` 必為 `Mapping`，且不以 `or` 遮蔽無效 falsy 值如 `{}`/`[]`/`False`，驗證失敗回 `external_ref=None`；`verify_stored_completion_evidence` 同步嚴格驗 ID）；`services/execution/engine.py`、`services/execution/worker.py::_commit_observation`、`tests/full_v1/execution/memory.py`（統一呼叫 `policy.validate_external_id`，`applied_payload["external_ref"]` 改記驗證後 ID，非 `SUCCEEDED` 嚴格檢查 `connector_account_id` 為 `str`） | 舊版（`011997a`）Probe 2：派送後呼叫 `svc.process_inbound_event(..., external_ref=None, observed_payload={"listing_id": {}})`，實得 `PROBE2: dispatch=PENDING applied=True classification=APPLY work_status=COMPLETED ev_count=1 ev_ref='{}'`。修正版：同 Probe 2 回 `PROBE2: dispatch=PENDING applied=False classification=NEEDS_VERIFICATION reasons=('INVALID_LISTING_ID', 'MISSING_EXTERNAL_REF') work_status=VERIFYING ev_count=0`；單元與 PG 16.2 回歸涵蓋 `{}`、`[]`、`True`、`False`、`123`、`"{}"`、`"[]"`、`"null"`、`"true"`、`"false"`、`"inbox:1"`、`"bad id"`（含高序號 98/99 不推進序號、0 證據）、worker `Succeeded(external_reference="{}")`/`data={"listing_id":{}}` 維持 `VERIFYING`、儲存證據 `"{}"`/`"[]"`/`"True"`/`"False"` 維持 `VERIFYING`，以及合法 `observed_payload={"listing_id":"ota-listing-1"}` 正常完成 | Probe（舊 `011997a` 錯誤結案 `ev_ref='{}'` → 新版 `NEEDS_VERIFICATION`、`ev_count=0`、exit 0）；單元：`test_verify_completion_postcondition_and_stored_evidence_rules`、`test_inbox_dedupe_conflict_stale_and_contradiction`、`test_worker_commit_rejects_invalid_external_id_and_inbound_notification_requires_positive_status`；PG 16.2：`test_inbox_dedupe_conflict_stale_and_contradiction_in_pg`、`test_invalid_stored_completion_evidence_keeps_work_verifying_in_pg` | 未測真實供應商 payload 差異 |
| Finding 3：正向驗證通知送達狀態（區分 `DELIVERED` 與 `ACCEPTED`） | `services/execution/policy.py`（以正向白名單 `DELIVERED_NOTIFICATION_STATES={"DELIVERED"}` 與 `ACCEPTED_NOTIFICATION_STATES={"ACCEPTED","DELIVERED"}` 取代舊負向排除集合 `_NON_DELIVERED_NOTIFICATION_STATES`；`expected_evidence_type` 對未知或非字串 `delivery_requirement` 回 `None`；`verify_completion_postcondition` 對 `NOTIFICATION_DELIVERED` 與 `NOTIFICATION_ACCEPTED` 均正向驗證 `delivery_status`／`status`，缺值、未送達、未知值或非字串一律拒收，不以 `or` 遮蔽無效值） | 舊版（`011997a`）Probe 3：`PROBE3: undelivered=(valid=True, type=NOTIFICATION_DELIVERED, reasons=()) empty=(valid=True, type=NOTIFICATION_DELIVERED, reasons=()) delivered=(valid=True, type=NOTIFICATION_DELIVERED, reasons=())`。修正版：同 Probe 3 回 `PROBE3: undelivered=(valid=False, type=NOTIFICATION_DELIVERED, reasons=('NOTIFICATION_NOT_DELIVERED',)) empty=(valid=False, type=NOTIFICATION_DELIVERED, reasons=('NOTIFICATION_NOT_DELIVERED',)) delivered=(valid=True, type=NOTIFICATION_DELIVERED, reasons=())`；單元 `test_notification_postcondition_requires_positive_delivery_or_acceptance`、inbound 與 PG 16.2 `test_notification_postcondition_delivered_and_accepted_in_pg` 分測 `DELIVERED` 與 `ACCEPTED`：缺狀態、`UNDELIVERED`、`ACCEPTED`（對 `DELIVERED` 要求）、`QUEUED`、未知值、物件/陣列/布林於高序號 50 皆回 `NEEDS_VERIFICATION`、0 證據、不推進序號，僅符合契約的狀態與對應 `evidence_type` 才完成 | Probe（舊 `011997a` 全回 `valid=True` → 新版僅 `DELIVERED` 為 `True`、exit 0）；單元：`tests/full_v1/execution/test_execution_policy.py`、`test_execution_worker_and_lifecycle.py`；PG 16.2：`tests/db/full_v1_execution/test_inbox_schedule_and_obligations.py::test_notification_postcondition_delivered_and_accepted_in_pg` | 未測真實通知渠道 webhook／回執 |
| 完整回歸、靜態與前端檢查 | `services/execution/`、`tests/full_v1/execution/`、`tests/db/full_v1_execution/`、`specs/full_v1/execution/README.md` | 單元、全倉非 DB、隔離 PG 16.2 `tests/db/full_v1_execution/` 與非 TCP 全套 `tests/db`、靜態驗證與前端回歸全數通過 | `/tmp/v/bin/python -B -m pytest -p no:cacheprovider -v tests/workbench_service_test.py tests/full_v1/execution tests/full_v1_application_views`（exit 0，`89 passed, 561 warnings, 2 subtests passed in 13.95s`）；`/tmp/v/bin/python -B -m pytest -p no:cacheprovider -q tests --ignore=tests/db`（exit 0，`2870 passed, 617 warnings, 259 subtests passed in 36.45s`）；隔離 PG 16.2（`/tmp/scope-pg/pgserver/pginstall/bin`，私有 Unix socket `listen_addresses=''`，結束即停止並移除暫存目錄）`/tmp/v/bin/python -B -m pytest -p no:cacheprovider -v tests/db/full_v1_execution/`（exit 0，`17 passed, 146 warnings in 14.22s`）；`/tmp/v/bin/python -B -m pytest -p no:cacheprovider -q tests/db --ignore=tests/db/full_v1_integration --ignore=tests/db/full_v1_recovery`（exit 0，`683 passed, 146 warnings in 83.86s`）；`python3 scripts/validate_repository.py`、`python3 scripts/eng09_preflight.py --env-file .env.example --example`、`python3 scripts/check_secret_hygiene.py`、`node tests/workbench_frontend_test.cjs`（11/11）、`node tests/prototype-regression.cjs`（18/18）、`git diff --check origin/dev...HEAD` 均 exit 0 | **略過**：`tests/db/full_v1_integration` 與 `tests/db/full_v1_recovery`（需 TCP localhost，待 push 更新 PR #105 後由 hosted CI `db-repository-tests` 覆蓋）；未執行瀏覽器 E2E 或真實外部渠道 |

## 2026-12-20 獨審退修修復與驗證紀錄（基於 `ed6b58666b6abbe532ed976063369b0ba53d2d86` / PR #105）

本輪切至 `antigravity2/fv1-execution`（`ed6b58666b6abbe532ed976063369b0ba53d2d86`，與 PR #105 head 一致；完整保留上方前輪全部證據，未 rebase/reset/amend/強推）。所有 10 個修改檔案嚴格限於 `write_scopes` 內。

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現（`ed6b5866`）→ 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| Finding 1：跨渠道／缺渠道回執誤結案、保留合法 `submission → listing` 映射 | `services/workbench/service.py`（建立 child `ACTION` 時於 `postcondition` 寫入 `channel` 及選填 `listing_id`）；`db/repository/execution_repository.py`（新增 `list_trusted_external_refs_for_work`，僅取 `DISPATCH`/`RECONCILE` 觀察值，排除 `VERIFY`）；`services/execution/policy.py`（新增 `_verify_channel_binding`（外層 `channel` 不遮蔽內層 `payload["channel"]`，`publication.*` 必填且須一致）與 `_verify_operation_correlation`（拒收無關與跨任務 ref，保留合法 `submission → listing` 映射）；`verify_completion_postcondition` 嚴格比對外內 `observed_sales_state`/`sales_state` 不可矛盾；`verify_stored_completion_evidence` 擋跨任務 ref 並放行已記錄映射）；`services/execution/engine.py`（新增 `_TRUSTED_CORRELATION_EVENTS`、`_UNTRUSTED_OR_UNATTRIBUTED_REASONS`、`_task_correlation_context`，排除 `execution.inbound_verification_required`；`process_inbound_event` 支援選填 `submission_ref`/`reconciliation_token`/`business_key` 並於映射時記 `submission_ref`；不可歸屬原因設 `safe_ext_ref=None` 且維持原狀態）；`services/execution/worker.py::_commit_observation`（讀 `recon_ctx` 並傳入 `expected_external_ref`/`expected_reconciliation_token`/`expected_business_key`，僅在尚未持久化 `external_reference` 如 `UNKNOWN` 回覆遺失後才帶入 context correlation）；`tests/full_v1/execution/memory.py`（同步對齊 `_task_correlation_context_unlocked` 與 `valid_evidence`） | 舊版（`ed6b5866`）Probe 1a（`PARTNER` 收 `WEB` ref 且外層 `PARTNER` 遮蔽內層 `payload.channel="WEB"`）：`[('PARTNER', 'APPLY', None), ('WEB', 'APPLY', None)] work_status=COMPLETED`（兩筆證據皆 `:web`）。Probe 1b（兩者省略 `channel` 與 `payload` 皆傳 `WEB` ref）：`[('PARTNER', 'APPLY', None), ('WEB', 'APPLY', None)] work_status=COMPLETED`。修正版：Probe 1a `PARTNER` 回 `NEEDS_VERIFICATION`（`EXTERNAL_REF_MISMATCH`, `OPERATION_CORRELATION_MISMATCH`, `CHANNEL_MISMATCH`），`WEB` 合法 `APPLY`，Work 維持 `WAITING_EXTERNAL`；Probe 1b 兩者皆 `NEEDS_VERIFICATION`（`MISSING_CHANNEL` 且 `PARTNER` 另含 `EXTERNAL_REF_MISMATCH`, `OPERATION_CORRELATION_MISMATCH`），0 證據；Probe 1c 各自合法回執（含 `PARTNER` 映射至 `ota-partner-listing-99`）皆 `APPLY`、Work `COMPLETED` | Probe（`/tmp/venv/bin/python -B` 舊 `ed6b5866` 誤結案 → 新版拒收且映射正常、exit 0）；單元：`tests/full_v1/execution/test_execution_policy.py::test_channel_correlation_and_submission_to_listing_mapping`、`tests/full_v1/execution/test_execution_worker_and_lifecycle.py::test_cross_channel_and_missing_channel_receipts_rejected_while_mapping_passes`、`tests/full_v1_application_views/test_external_result_consistency.py::test_mixed_channels_require_verified_readback_for_both`；PG 16.2：`tests/db/full_v1_execution/test_inbox_schedule_and_obligations.py::test_cross_channel_and_unattributed_inbound_rejected_with_mapping_in_pg` | 外部渠道仍為 `OtaDelayedPublicationMock` 模擬邊界；未測真實供應商 webhook |
| Finding 2：非成功入站事件（`FAILED`/`CANCELLED`/`PENDING`/`UNKNOWN`）缺帳號或關聯誤改狀態 | `services/execution/policy.py`（新增 `verify_inbound_source_and_correlation`，對已綁定帳號/環境/操作關聯的任務 fail-closed 要求 `connector_account_id` 不可為 `None`、環境一致、至少一項相符操作關聯且不得跨任務或外內渠道矛盾）；`services/execution/engine.py` 與 `tests/full_v1/execution/memory.py`（非 `SUCCEEDED` 分支改呼叫 `verify_inbound_source_and_correlation`，失敗進 `NEEDS_VERIFICATION`、維持原狀態、不寫 `execution.inbound_event_applied` 以免污染 `source_sequence`） | 舊版（`ed6b5866`）Probe 2（派送後僅傳 `tenant_id`/`task_id`/`event_id`/`source_event_id`/`producer`/`environment`/`source_sequence`/`now`, `outcome="FAILED"`，省略 `connector_account_id` 與 `external_ref`）：`[('PARTNER', 'APPLY', None), ('WEB', 'APPLY', None)] work_status=FAILED`。修正版：高序號 50 皆回 `NEEDS_VERIFICATION`（`MISSING_SOURCE_ACCOUNT`, `MISSING_OPERATION_CORRELATION`），Work 維持 `WAITING_EXTERNAL`；後續帶正確帳號與各自 ref 的低序號 2 皆 `APPLY`、Work `FAILED` | Probe（舊 `ed6b5866` 誤標 `FAILED` → 新版拒收且合法低序號收尾、exit 0）；單元：`tests/full_v1/execution/test_execution_policy.py::test_inbound_source_and_correlation_for_non_succeeded_events`、`tests/full_v1/execution/test_execution_worker_and_lifecycle.py::test_non_succeeded_inbound_requires_source_and_correlation`；PG 16.2：`tests/db/full_v1_execution/test_inbox_schedule_and_obligations.py::test_cross_channel_and_unattributed_inbound_rejected_with_mapping_in_pg`（含 DB 斷言 `inbox_event.connector_account_id IS NULL`） | PG 測試中雙渠道依序派送採用既有 `dispatch_task(..., aggregate=False)` 後統一 `aggregate_work` 模式（未動 `write_scopes` 外之 `services/authorization/repository.py`） |
| Finding 3：必要通知不可被 `postcondition.evidence_type` 降級或跳過 | `services/execution/policy.py`（新增 `_canonical_evidence_type_for_operation` 與 `_has_postcondition_evidence_type_conflict`；重寫 `expected_evidence_type`，已知 operation 一律由 `operation` 與 `delivery_requirement` 決定，衝突 `postcondition.evidence_type` 回 `None`；`verify_completion_postcondition` 拒收 `POSTCONDITION_EVIDENCE_TYPE_CONFLICT` 且通知檢查改直接依 `delivery_requirement` 判定；`verify_stored_completion_evidence` 同步拒收衝突） | 舊版（`ed6b5866`）Probe 3：`NOTIFICATION_ACCEPTED` 與 `CHANNEL_PUBLICATION_READBACK` 覆寫 `delivery_requirement="DELIVERED"` 並傳 `delivery_status="ACCEPTED"`，實得 `inbound=APPLY work=COMPLETED ev_count=1 policy_valid=True stored_ok=True`；對照 `NOTIFICATION_DELIVERED` 為 `NEEDS_VERIFICATION/VERIFYING/0 證據`。修正版：兩衝突類型皆回 `inbound=NEEDS_VERIFICATION work=VERIFYING ev_count=0 policy_valid=False`（`POSTCONDITION_EVIDENCE_TYPE_CONFLICT`, `NOTIFICATION_NOT_DELIVERED`）`stored_ok=False`（`POSTCONDITION_EVIDENCE_TYPE_CONFLICT`, `EVIDENCE_TYPE_MISMATCH`）；一致 `postcondition` + `DELIVERED` 正常 `COMPLETED` | Probe（舊 `ed6b5866` 放行 → 新版三路徑全拒、exit 0）；單元：`tests/full_v1/execution/test_execution_policy.py::test_postcondition_evidence_type_cannot_downgrade_or_bypass_requirements`、`tests/full_v1/execution/test_execution_worker_and_lifecycle.py::test_postcondition_evidence_type_cannot_downgrade_notification_delivery`；PG 16.2：`tests/db/full_v1_execution/test_inbox_schedule_and_obligations.py::test_postcondition_evidence_type_conflict_rejected_in_pg` | 未測真實通知渠道 webhook／回執 |
| 完整回歸、靜態與前端檢查 | `db/repository/execution_repository.py`、`services/execution/`、`services/workbench/service.py`、`tests/full_v1/execution/`、`tests/db/full_v1_execution/`、`specs/full_v1/execution/README.md` | 單元/應用視圖、全倉非 DB、隔離 PG 16.2 `tests/db/full_v1_execution/` 與非 TCP 全套 `tests/db`、靜態驗證與前端回歸全數通過 | `/tmp/v/bin/python -B -m pytest -p no:cacheprovider -v tests/workbench_service_test.py tests/full_v1/execution tests/full_v1_application_views`（exit 0，`95 passed, 614 warnings, 2 subtests passed in 15.87s`）；`/tmp/v/bin/python -B -m pytest -p no:cacheprovider -q tests --ignore=tests/db`（exit 0，`2876 passed, 670 warnings, 259 subtests passed in 38.64s`）；隔離 PG 16.2（`/tmp/scope-pg/pgserver/pginstall/bin`，私有 Unix socket，測完立即停止並清除暫存目錄）`/tmp/v/bin/python -B -m pytest -p no:cacheprovider -v tests/db/full_v1_execution/`（exit 0，`19 passed`）；`/tmp/v/bin/python -B -m pytest -p no:cacheprovider -q tests/db --ignore=tests/db/full_v1_integration --ignore=tests/db/full_v1_recovery`（exit 0，`685 passed, 190 warnings in 114.07s`）；`python3 -B scripts/validate_repository.py`、`python3 -B scripts/eng09_preflight.py --env-file .env.example --example`、`python3 -B scripts/check_secret_hygiene.py`、`node tests/workbench_frontend_test.cjs`（11/11）、`node tests/prototype-regression.cjs`（18/18）、`git diff --check HEAD` 均 exit 0 | **略過**：`tests/db/full_v1_integration` 與 `tests/db/full_v1_recovery`（需 TCP localhost，待 push 更新 PR #105 後由 hosted CI `db-repository-tests` 覆蓋）；未執行瀏覽器 E2E 或真實外部渠道 |

## 2026-12-20 獨立退修修復紀錄（基底 `d0fac7a545557cd4824b757e47b708fb41c20136`，P1：worker 連續 `RECONCILE` 污染可信操作關聯）

### 根因定位

- `services/execution/worker.py::_commit_observation`（舊 L1014-1025, L1074）：`Succeeded` 驗證失敗時將拒收的 `result.external_reference` 寫入 `execution.verification_incomplete` 的 `external_reference` 與 `execution_attempt_observation.external_ref`；`Pending` 分支（舊 L937-952）未對已持久化主錨點或其他任務 refs 驗證即覆寫。
- `services/execution/worker.py::PostgresExecutionStorage.get_reconciliation_context`（舊 L430-448）與 `tests/full_v1/execution/memory.py`（舊 L254-270）：未過濾事件類型且後寫覆蓋前寫，把已拒收 ref 當作下一輪 `expected_external_ref`。
- `services/execution/engine.py`（舊 L168-174, L207-218, L254-292）與 `services/execution/policy.py`（舊 L281-283, L758-760）：`_TRUSTED_CORRELATION_EVENTS` 含 `execution.verification_incomplete`、未保護首個可信主錨點，且丟棄與 `expected_external_ref` 相同之其他任務 ref；`db/repository/execution_repository.py::list_trusted_external_refs_for_work`（舊 L551-578）收入所有 `DISPATCH`/`RECONCILE` 非空 `external_ref`。
- `services/workbench/repository.py::get_task_context`（舊 L380-396）：未區分可信事件即覆寫任務脈絡。

### 驗證對照表（依 §0.7）

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現（`d0fac7a5`）→ 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| P1：雙渠道 WEB + PARTNER 連續 `RECONCILE` 回 `PARTNER` ref 不得污染可信關聯 | `db/repository/execution_repository.py::list_trusted_external_refs_for_work`（排除 `execution.verification_incomplete` 與無 `waiting_external` 之 `RECONCILE/PENDING`）；`services/execution/policy.py`（移除 `other_refs` 中 `expected_external_ref` 之剔除）；`services/execution/engine.py`（移除 `verification_incomplete`、新增 `get_task_reconciliation_context`、保護首個主錨點、補齊 `INVALID_EXTERNAL_REF`/`INVALID_LISTING_ID`/`LISTING_ID_MISMATCH`）；`services/execution/worker.py`（`Pending`/`Succeeded` 皆校驗並將拒收線索隔離為 `rejected_external_ref`，`observation.external_ref=None`，`UNKNOWN` 遇不可信來源維持 `UNKNOWN`，合法 `submission->listing` 另記 `submission_ref`）；`services/workbench/repository.py::get_task_context`（改用 `engine.get_task_reconciliation_context`）；`tests/full_v1/execution/memory.py`（同步隔離語意） | **舊版（`d0fac7a5`）Probe A**：`r1=('VERIFYING', 2)`（2 筆？實為無證據時 `len` 受 `if` 誤印）、`r2=('DONE', True)`、`r3=('DONE', 'COMPLETED')`、`evs=[...:partner, ...:partner]`。**修正版 Probe A**：`r1=('VERIFYING', 1)`、`r2=('VERIFYING', False)`、`r3=('DONE', 'VERIFYING')`、`evs_count=1`、`evs_match_partner_only=True`。合法 `submission -> listing` 映射與 `UNKNOWN` 恢復於單元與 PG 測試皆通過 `COMPLETED` | Probe A/B1/B2（`/tmp/venv/bin/python -B -c ...`，exit 0）；`tests/full_v1/execution/test_execution_policy.py::test_overlapping_expected_and_other_task_external_ref_still_rejected`；`tests/full_v1/execution/test_execution_worker_and_lifecycle.py::test_repeated_rejected_reconcile_refs_never_poison_correlation_and_preserve_recovery`；PG 16.2：`tests/db/full_v1_execution/test_inbox_schedule_and_obligations.py::test_repeated_rejected_reconcile_refs_isolated_in_pg`（含 DB 斷言 `observation.external_ref IS NULL`、`rejected_external_ref` 隔離與讀側防禦舊式污染事件/觀察） | 註：隔離 PG 測試以 Unix socket 執行並使用 superuser URL（`db.connect` 仍會切換 `SET ROLE app_role` 驗證 RLS）；未測真實外部 OTA 渠道 |
| P1：單渠道 WEB `unrelated-999` 連續兩次拒收、原正確 ref 可完成 | 同上 | **舊版（`d0fac7a5`）**：Probe B1 `r1=VERIFYING r2=DONE work=COMPLETED evs=['unrelated-999']`；Probe B2 `r1=VERIFYING r2=VERIFYING work=VERIFYING evs=[]`。**修正版**：Probe B1 `r1=VERIFYING r2=VERIFYING work=VERIFYING evs=[]`；Probe B2 `r1=VERIFYING r2=DONE work=COMPLETED evs_match_web=True` | 同上（Probe B1/B2 exit 0，單元與 PG 16.2 回歸均覆蓋 `Succeeded` 與 `Pending(unrelated-999)` 拒收及原 ref 恢復完成） | 同上 |
| 完整回歸、靜態與前端檢查 | `db/repository/execution_repository.py`、`services/execution/`、`services/workbench/repository.py`、`tests/full_v1/execution/`、`tests/db/full_v1_execution/`、`specs/full_v1/execution/README.md` | 全部單元/應用視圖、全倉非 DB、隔離 PG 16.2 `tests/db/full_v1_execution/` 與非 TCP 全套 `tests/db`、靜態驗證與前端回歸均通過 | `/tmp/venv/bin/python -B -m pytest -p no:cacheprovider -v tests/workbench_service_test.py tests/full_v1/execution tests/full_v1_application_views`（exit 0，`97 passed, 646 warnings, 2 subtests passed in 16.67s`）；`/tmp/v/bin/python -B -m pytest -p no:cacheprovider -q tests --ignore=tests/db`（exit 0，`2878 passed, 702 warnings, 259 subtests passed in 41.52s`）；隔離 PG 16.2（`/tmp/scope-pg/pgserver/pginstall/bin`，私有 Unix socket，測完自動停止清除）`/tmp/v/bin/python -B -m pytest -p no:cacheprovider -v tests/db/full_v1_execution/`（exit 0，`20 passed, 223 warnings in 25.65s`）；`/tmp/v/bin/python -B -m pytest -p no:cacheprovider -q tests/db --ignore=tests/db/full_v1_integration --ignore=tests/db/full_v1_recovery`（exit 0，`686 passed, 223 warnings in 107.31s`）；`python3 -B scripts/validate_repository.py`、`python3 -B scripts/eng09_preflight.py --env-file .env.example --example`、`python3 -B scripts/check_secret_hygiene.py`、`node tests/workbench_frontend_test.cjs`（11/11）、`node tests/prototype-regression.cjs`（18/18）、`git diff --check d0fac7a545557cd4824b757e47b708fb41c20136` 全 exit 0 | **略過**：`tests/db/full_v1_integration` 與 `tests/db/full_v1_recovery`（需 TCP localhost，待 push 更新 PR #105 後由 hosted CI `db-repository-tests` 覆蓋）；未執行瀏覽器 E2E 或真實外部渠道／部署 |

---

## Codex 獨審 `e67bd591b701ffad7723596f4a98d74b79e94f8d` P1 退修修復紀錄

- 基線候選：`e67bd591b701ffad7723596f4a98d74b79e94f8d`（分支 `antigravity2/fv1-execution`，PR #105）。
- 契約依據：[docs/sd/connector-result-and-reconciliation.md](../../../docs/sd/connector-result-and-reconciliation.md) §3–4、[docs/sd/work-execution-contract.md](../../../docs/sd/work-execution-contract.md) §4、§6.2。
- 根因定位：
  - `services/execution/worker.py`（舊 L923–997）：`Pending` 僅校驗 `external_reference` 未校驗 `reconciliation_token`；`Unknown` 直接採信並寫入 `execution.result_unknown.reconciliation_token`（未校驗 token 與 optional `external_reference`）。
  - `services/execution/engine.py`（舊 L267、L339）與 `tests/full_v1/execution/memory.py`（舊 L274、L698）：兩條讀路徑對 `reconciliation_token` 採後寫覆蓋，導致跨任務 token 或舊污染事件覆蓋既有錨點。
- 修復摘要：
  1. `services/execution/policy.py`：新增 `TRUSTED_CORRELATION_EVENTS` 與純函式 `extract_task_correlation_context`（依時間序鎖定每個任務首個可信 `external_reference`/`reconciliation_token` 錨點，跳過跨任務或與既有錨點衝突之污染事件且不將污染值併入兄弟任務 `other_task_*` 集合）；`_verify_operation_correlation`、`verify_inbound_source_and_correlation`、`verify_completion_postcondition` 支援 `other_task_reconciliation_tokens`，對全部 token 候選值（含 payload）強制檢查跨任務與錯配並回 `RECONCILIATION_TOKEN_MISMATCH`。
  2. `services/execution/engine.py` 與 `tests/full_v1/execution/memory.py`：改用共用 `policy.extract_task_correlation_context`，`_UNTRUSTED_OR_UNATTRIBUTED_REASONS` 納入 `RECONCILIATION_TOKEN_MISMATCH`/`INVALID_RECONCILIATION_TOKEN`，並於 `process_inbound_event` 兩條分支傳入 `other_task_reconciliation_tokens`；`services/workbench/repository.py::get_task_context` 沿用 `engine.get_task_reconciliation_context` 自動同步受益。
  3. `services/execution/worker.py`：`reconcile_task` 傳遞 `request_reconciliation_token` 至 `_commit_observation`；`Pending`/`Unknown` 分支統一校驗 `external_reference` 與 `reconciliation_token`（對照持久化錨點與 `other_task_reconciliation_tokens`），錯配時寫入 `execution.verification_incomplete`（僅記 `rejected_external_ref`/`rejected_reconciliation_token`，不含 `external_reference`/`reconciliation_token`，`observation.external_ref=None`），保留原 `TIMEOUT`/`CONNECTION_RESET`/`PARSE_ERROR` 傳輸判定與既有可信上下文；`Succeeded` 分支亦傳入 `other_task_reconciliation_tokens` 與 `expected_recon`，並在失敗時隔離記錄 `rejected_reconciliation_token`。

### 驗證對照表（依 §0.7）

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現（`e67bd591`）→ 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| P1：`Pending(web_ref, partner_token, ...)` 錯配 token 覆蓋 WEB 上下文，重啟永久無法核對 | `services/execution/worker.py::ExecutionWorker.reconcile_task`/`_commit_observation`；`services/execution/policy.py::extract_task_correlation_context`/`_verify_operation_correlation`；`services/execution/engine.py::_task_correlation_context`/`get_task_reconciliation_context`；`tests/full_v1/execution/memory.py` | **舊版（`e67bd591`）Probe P1-A**：`r1_status=WAITING token_changed=True token_is_partner=True after=EXC=ValueError: reconciliation_token does not match the persisted tenant/business_key context`。**修正版 Probe P1-A**：`r1_status=VERIFYING token_changed=False token_is_partner=False after=status=DONE dispatch_attempts=1` | `/tmp/venv/bin/python -B` Probe P1-A（exit 0）；`tests/full_v1/execution/test_execution_worker_and_lifecycle.py::test_mismatched_reconciliation_token_isolated_and_restart_recovers`；PG 16.2：`tests/db/full_v1_execution/test_inbox_schedule_and_obligations.py::test_mismatched_reconciliation_token_isolated_and_restart_recovers_in_pg` | 隔離 PG 以 Unix socket 與 superuser admin / `eng02_test_app_user`（`SET ROLE app_role` 驗證 RLS）執行；未測真實外部 OTA 渠道 |
| P1：`Unknown(partner_token, "TIMEOUT", "ev", now, partner_ref)` 錯配 token/ref 覆蓋 WEB 上下文 | 同上 | **舊版（`e67bd591`）Probe P1-B**：`r1_status=UNKNOWN token_changed=True token_is_partner=True after=EXC=ValueError: reconciliation_token does not match the persisted tenant/business_key context`。**修正版 Probe P1-B**：`r1_status=UNKNOWN token_changed=False token_is_partner=False after=status=DONE dispatch_attempts=1`（`transport_result=TIMEOUT`、`observation.external_ref IS NULL`、`execution.verification_incomplete` 隔離） | `/tmp/venv/bin/python -B` Probe P1-B（exit 0）；同上單元與 PG 16.2 回歸 | 同上 |
| 正向對照、初始 UNKNOWN 錯配與舊污染事件重讀／inbound 一致性 | 同上 + `tests/full_v1/execution/test_execution_policy.py` | **Probe P1-Ctrl**（舊/新）：`r1_status=WAITING token_changed=False token_is_partner=False after=status=DONE dispatch_attempts=1`。初始 `simulate_response_lost=True` 遇 `Pending(web_ref, partner_token)` 維持 `UNKNOWN` 不綁定；舊版污染 `waiting_external`/`result_unknown` 重讀不覆蓋、不污染兄弟任務，且 `process_inbound_event` 拒收 `partner_token`（`RECONCILIATION_TOKEN_MISMATCH`，無 `ENVIRONMENT_MISMATCH`）並接受原 `web_token` 完成 `DONE`/`COMPLETED` | Probe P1-Ctrl（exit 0）；`tests/full_v1/execution/test_execution_policy.py::test_extract_task_correlation_context_ignores_polluted_cross_task_token_events`、`test_other_task_reconciliation_token_rejected_even_without_expected_token`；單元與 PG 16.2 回歸 | 同上 |
| 完整回歸、靜態與前端檢查 | `services/execution/{policy,engine,worker}.py`、`tests/full_v1/execution/`、`tests/db/full_v1_execution/`、`specs/full_v1/execution/README.md` | 目標單元/視圖、全倉非 DB、隔離 PG 16.2 `tests/db/full_v1_execution/`、靜態/衛生/前端回歸均通過 | `/tmp/venv/bin/python -B -m pytest -p no:cacheprovider -v tests/workbench_service_test.py tests/full_v1/execution tests/full_v1_application_views`（exit 0，`100 passed, 700 warnings, 2 subtests passed in 17.42s`）；`/tmp/v/bin/python -B -m pytest -p no:cacheprovider -q tests --ignore=tests/db`（exit 0，`2881 passed, 756 warnings, 259 subtests passed in 40.83s`）；隔離 PG 16.2 `/tmp/v/bin/python -B -m pytest -p no:cacheprovider -v tests/db/full_v1_execution/`（exit 0，`21 passed, 256 warnings in 26.76s`）；`python3 -B scripts/validate_repository.py`、`python3 -B scripts/eng09_preflight.py --env-file .env.example --example`、`python3 -B scripts/check_secret_hygiene.py`、`node tests/workbench_frontend_test.cjs`（11/11）、`node tests/prototype-regression.cjs`（18/18）、`git diff --check` 全 exit 0 | **未驗**：`tests/db/full_v1_integration` 與 `tests/db/full_v1_recovery`（需 TCP localhost，待 push 更新 PR #105 後由 hosted CI `db-repository-tests` 覆蓋）；瀏覽器 E2E；真實外部渠道與部署 |

## 2026-12-20 獨審退修修復與驗證紀錄（基於 `c3601e6e508b9cf472a320732668fe0f4ec05940` / PR #105）

本輪切至 PR #105 分支 `antigravity2/fv1-execution`（`c3601e6e508b9cf472a320732668fe0f4ec05940`，與遠端一致；保留上述全數歷史證據，未 rebase/reset/amend/強推）。所有修改嚴格限於 `write_scopes` 內。

### 根因與修正

- **根因**：`ExecutionWorker.dispatch_task` TX1 寫入 `execution.dispatch_started` 時僅保存 `business_key` 而未持久化任務對應之 `reconciliation_token`，且呼叫 `_commit_observation` 未傳遞 `request_reconciliation_token`。當 WEB 先於兄弟任務 PARTNER 派送且首次 `submit_publication` 回傳 PARTNER 的 `reconciliation_token` 時，`expected_recon` 為空且 `other_task_reconciliation_tokens` 為空，錯誤 token 成為 WEB 首個可信錨點，導致 PARTNER 正常派送被誤隔離為 `VERIFYING`，且重啟後 `reconcile_task(WEB)` 優先採用錯值拋出 `ValueError`。
- **修正**：
  1. `services/execution/worker.py::ExecutionWorker._default_reconcile_token`：依已綁定 connector 與 `(tenant_id, business_key)` 推導權威 token（優先呼叫 `reconciliation_token_for`/`_token`，其次 `account.reference("publication.reconcile", bkey)`），並以 `NonCallableMock` 防護避免誤觸 `Mock` 自動屬性建立。
  2. `ExecutionWorker.dispatch_task` TX1/TX2：派送前即在 `execution.dispatch_started`（work_event 與 outbox_event）持久化 `reconciliation_token`，並傳遞 `request_reconciliation_token` 給 `_commit_observation`。
  3. `ExecutionWorker.reconcile_task` TX1：以已綁定 connector 核對持久化 `reconciliation_token`，若舊資料已被錯值污染則改採權威 token 唯讀查核，不讓錯值引發 `ValueError` 卡死恢復。
  4. `ExecutionWorker._commit_observation`（`Pending`/`Unknown`/`Succeeded` 分支）：以已綁定 connector 之權威 token（其次 `request_reconciliation_token`、持久化值）核對回應歸屬；錯配隔離為 `execution.verification_incomplete`（不含 `reconciliation_token`/`external_reference`，`observation.external_ref=None`），不綁定也不占用兄弟任務 token。`Succeeded` 在尚無 `external_reference` 時傳入 `pass_recon = expected_recon`。
  5. **嚴格關聯邊界（Option A）**：保留 `policy._verify_operation_correlation` 與 `execution.dispatch_started` 持久化 `reconciliation_token` 不變；既有測試 `test_worker_commit_rejects_invalid_external_id_and_inbound_notification_requires_positive_status` 之 `evt-valid-payload-id` 呼叫補上已綁定 `reconciliation_token`，驗證尚無 `external_reference` 時仍須具備合法操作關聯。

### 驗證對照表（依 §0.7）

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現（`c3601e6e`）→ 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| P1：首次 dispatch `Pending` 錯配兄弟 token 成為首個可信錨點（WEB 先、PARTNER 後） | `services/execution/worker.py::_default_reconcile_token`/`dispatch_task`/`reconcile_task`/`_commit_observation` | **舊版（`c3601e6e`）Probe P1-D1**：`web_d=WAITING partner_d=VERIFYING web_after=(EXC=ValueError: reconciliation_token does not match the persisted tenant/business_key context ...) partner_after=(status=DONE) work_after=WAITING_EXTERNAL dispatch_attempts=(1,1)`。**修正版 Probe P1-D1**：`web_d=VERIFYING partner_d=WAITING web_after=(status=DONE) partner_after=(status=DONE) work_after=COMPLETED dispatch_attempts=(1,1)` | `/tmp/venv/bin/python -B` Probe P1-D1（exit 0）；`tests/full_v1/execution/test_execution_policy.py::test_extract_task_correlation_context_anchors_dispatch_started_token_before_polluted_first_response`；`tests/full_v1/execution/test_execution_worker_and_lifecycle.py::test_initial_dispatch_mismatched_reconciliation_token_isolated_both_orders_and_restart_recovers`；PG 16.2：`tests/db/full_v1_execution/test_inbox_schedule_and_obligations.py::test_initial_dispatch_mismatched_reconciliation_token_isolated_and_restart_recovers_in_pg` | 隔離 PG 16.2 以私有 Unix socket（`listen_addresses=''`）與 `eng02_test_app_user`（`app_role` RLS）執行；未測真實外部 OTA 渠道 |
| P1：首次 dispatch `Unknown`（`simulate_response_lost=True`）錯配兄弟 token 成為錨點 | 同上 | **舊版（`c3601e6e`）Probe P1-D2**：`web_d=UNKNOWN partner_d=VERIFYING web_after=(EXC=ValueError: reconciliation_token does not match the persisted tenant/business_key context ...) partner_after=(status=DONE) work_after=WAITING_EXTERNAL dispatch_attempts=(1,1)`。**修正版 Probe P1-D2**：`web_d=UNKNOWN partner_d=WAITING web_after=(status=DONE) partner_after=(status=DONE) work_after=COMPLETED dispatch_attempts=(1,1)`（`transport_result=CONNECTION_RESET`、`observation.external_ref IS NULL`、`execution.verification_incomplete` 隔離） | `/tmp/venv/bin/python -B` Probe P1-D2（exit 0）；同上單元與 PG 16.2 回歸 | 同上 |
| 合法對照、PARTNER→WEB 反序與舊版無 `dispatch_started.reconciliation_token` 遺留資料恢復 | 同上 + `tests/full_v1/execution/test_execution_worker_and_lifecycle.py`（含 `evt-valid-payload-id` 補綁定 token） | **Probe P1-DCtrl**（舊/新）：`web_d=WAITING partner_d=WAITING web_after=(status=DONE) partner_after=(status=DONE) work_after=COMPLETED dispatch_attempts=(1,1)`；PARTNER 先正常派送再 WEB `Pending`/`Unknown` 錯配、未替換 `Pending`/`Unknown` 對照，及舊版缺少 `dispatch_started.reconciliation_token` 且 `waiting_external` 被寫入兄弟 token 之模擬資料，重啟後皆正確收斂 `DONE`/`COMPLETED` 且各僅 1 次 `DISPATCH` | Probe P1-DCtrl（exit 0）；同上單元與 PG 16.2 回歸 | 同上 |
| 完整回歸、靜態、衛生與前端檢查 | `services/execution/worker.py`、`tests/full_v1/execution/`、`tests/db/full_v1_execution/`、`specs/full_v1/execution/README.md` | 目標單元/視圖、全倉非 DB、隔離 PG 16.2 `tests/db/full_v1_execution/`、靜態/衛生/前端回歸全數通過（PG 暫存目錄於退出時已自動停止並刪除） | `/tmp/venv/bin/python -B -m pytest -p no:cacheprovider -v tests/workbench_service_test.py tests/full_v1/execution tests/full_v1_application_views`（exit 0，`102 passed, 777 warnings, 8 subtests passed in 19.56s`）；`/tmp/v/bin/python -B -m pytest -p no:cacheprovider -q tests --ignore=tests/db`（exit 0，`2883 passed, 833 warnings, 265 subtests passed in 41.65s`）；隔離 PG 16.2 `/tmp/v/bin/python -B -m pytest -p no:cacheprovider -v tests/db/full_v1_execution/`（exit 0，`22 passed, 311 warnings in 29.94s`）；`python3 -B scripts/validate_repository.py`（exit 0）、`python3 -B scripts/eng09_preflight.py --env-file .env.example --example`（exit 0）、`python3 -B scripts/check_secret_hygiene.py`（exit 0）、`node tests/workbench_frontend_test.cjs`（exit 0，11/11）、`node tests/prototype-regression.cjs`（exit 0，18/18）、`git diff --check c3601e6 HEAD`（exit 0） | **未驗**：`tests/db/full_v1_integration` 與 `tests/db/full_v1_recovery`（需 TCP localhost，待 push 更新 PR #105 後由 hosted CI `db-repository-tests` 覆蓋）；瀏覽器 E2E；真實外部渠道與部署 |

## 2026-12-20 獨審退修 P1-A／P1-B 修復與驗證紀錄（基於 `57eb89ab05c64b0dd43db010be80822adce2e743` / PR #105）

本輪切至 PR #105 分支 `antigravity2/fv1-execution`（`57eb89ab05c64b0dd43db010be80822adce2e743`；保留全部歷史證據，未 rebase/amend/reset/強推）。所有修改嚴格限於 `write_scopes` 內。

### 根因與修正

- **P1-A 根因**：舊版缺少 `execution.dispatch_started.reconciliation_token` 且 `execution.waiting_external` 被寫入兄弟 token 時，`reconcile_task` TX1 僅在單次呼叫改用權威 token；`policy.extract_task_correlation_context` 仍讓首筆舊事件占用 `token_owner`，導致後續 `PARTNER` 合法 `dispatch_started` 被跳過、派送與查核皆誤拒為 `RECONCILIATION_TOKEN_MISMATCH`。
- **P1-B 根因**：`PARTNER` 首次派送 `UNKNOWN` 尚無已知 `external_reference` 時，若 `WEB` 首次 `submit_publication` 回應攜帶 `PARTNER` 之 `external_reference`（保持 `WEB` 正確 token），舊版將未核實的初次線索寫成可信事件及 observation，導致兩邊後續真實查核皆被判 `EXTERNAL_REF_MISMATCH` 卡死。
- **修正**：
  1. `services/execution/policy.py`：新增權威事件 `execution.correlation_verified`，將 `extract_task_correlation_context` 改為兩階段提取（Pass 1 先建立 `dispatch_started` / `correlation_verified` / `verified` / 經核實 `waiting_external` 權威錨點且不可被舊事件或偽造事件覆蓋；Pass 2 保留舊資料回退與映射邏輯，`superseded_external_reference` 排除舊觀察），並回傳 `external_reference_verified`、`reconciliation_token_verified`、`external_ref_owners`、`verified_external_ref_tasks`。
  2. `services/execution/engine.py` 與 `tests/full_v1/execution/memory.py`：同步透傳上述 4 個關聯核實欄位，確保 worker 與 inbox 共用同一權威歸屬語意。
  3. `services/execution/worker.py`：
     - 區分初次線索（`attempt_kind="DISPATCH"`）與查核核實（`attempt_kind="RECONCILE"`，`ref_verified` / `reconciliation_token_verified`）；在 `Pending`/`Unknown`/`Succeeded` 查核完成時，若偵測到持久化 token 與權威 token 不同，原子寫入 `execution.correlation_verified`（work_event + outbox，含 `superseded_reconciliation_token`），`execution.verified` 併寫入 `reconciliation_token` 與 `bound_*`。
     - 新增 `_resolve_unverified_ref_conflict`（僅於 `reconcile_task` 在資料庫交易外執行唯讀查核）：當目標回應自身與任務/token/channel 一致，且與未核實之自身或跨任務初次 `external_reference` 衝突時，透過綁定來源按原 `business_key` 唯讀探測候選兄弟；僅在兄弟來源正向證明歸屬衝突時（失敗/UNKNOWN/綁定不符一律 fail-closed），才於 TX2 經 TOCTOU 檢查後原子持久化雙方 `execution.correlation_verified`（含 `superseded_external_reference`）並重讀上下文，絕不放寬跨任務驗證或重送。

### 驗證對照表（依 §0.7）

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現（`57eb89ab`）→ 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| P1-A：舊資料污染 `waiting_external` token 仍占用兄弟 `PARTNER` | `services/execution/policy.py::extract_task_correlation_context`；`services/execution/engine.py::get_task_reconciliation_context`；`services/execution/worker.py::_commit_observation`/`_append_correlation_verified`；`tests/full_v1/execution/memory.py` | **舊版（`57eb89ab`）Probe P1-A**：`web_0105=DONE partner_0106=VERIFYING partner_0110=VERIFYING partner_0115=VERIFYING work=VERIFYING partner_incomplete_reasons=[RECONCILIATION_TOKEN_MISMATCH, OPERATION_CORRELATION_MISMATCH]x3 dispatch_counts=(1,1)`。**修正版 Probe P1-A**：`web_0105=DONE partner_0106=WAITING partner_0110=DONE work=COMPLETED partner_incomplete_reasons=[] correlation_verified_count=1 dispatch_counts=(1,1)`（無污染對照 `WAITING→DONE/COMPLETED`） | `/tmp/v/bin/python -B` Probe P1-A（exit 0）；`tests/full_v1/execution/test_execution_policy.py::test_extract_task_correlation_context_authoritative_repair_releases_legacy_polluted_token`；`tests/full_v1/execution/test_execution_worker_and_lifecycle.py::test_initial_dispatch_mismatched_reconciliation_token_isolated_both_orders_and_restart_recovers`（含 5a/5b/5c/5d 與 inbox 一致性）；PG 16.2：`tests/db/full_v1_execution/test_inbox_schedule_and_obligations.py::test_legacy_polluted_token_and_mismatched_initial_external_ref_recover_in_pg` | 隔離 PG 16.2 以私有 Unix socket（`listen_addresses=''`）與 `eng02_test_app_user`（`app_role` RLS）執行；未測真實外部 OTA 渠道 |
| P1-B：新資料初次錯配 `external_reference` 雙邊卡死 | `services/execution/policy.py::extract_task_correlation_context`；`services/execution/worker.py::_resolve_unverified_ref_conflict`/`_extract_verified_probe_ref`/`_apply_verified_correlation_repairs`/`_commit_observation`；`services/execution/engine.py`；`tests/full_v1/execution/memory.py` | **舊版（`57eb89ab`）Probe P1-B**：`partner_d=UNKNOWN web_d=WAITING web_0105=VERIFYING partner_0110=UNKNOWN work=WAITING_EXTERNAL incomplete_reasons=[(WEB,[OPERATION_CORRELATION_MISMATCH,EXTERNAL_REF_MISMATCH]),(PARTNER,[EXTERNAL_REF_MISMATCH,OPERATION_CORRELATION_MISMATCH])] dispatch_counts=(1,1)`。**修正版 Probe P1-B**：`partner_d=UNKNOWN web_d=WAITING web_0105=DONE partner_0110=DONE work=COMPLETED incomplete_reasons=[] correlation_verified_count=2 dispatch_counts=(1,1)`（未替換對照 `DONE/COMPLETED`；真實跨任務偽冒、`Unknown` 探測與 `unrelated-999` 皆 fail-closed 拒收無修復） | `/tmp/v/bin/python -B` Probe P1-B（exit 0）；`tests/full_v1/execution/test_execution_policy.py::test_extract_task_correlation_context_distinguishes_initial_clue_and_superseded_ref`；`tests/full_v1/execution/test_execution_worker_and_lifecycle.py::test_initial_dispatch_mismatched_external_reference_verified_by_bound_source_and_restart_recovers`；PG 16.2：`tests/db/full_v1_execution/test_inbox_schedule_and_obligations.py::test_legacy_polluted_token_and_mismatched_initial_external_ref_recover_in_pg` | 同上 |
| 完整回歸、靜態、衛生與前端檢查 | 本輪修改之 7 檔 + `specs/full_v1/execution/README.md` | 目標單元/視圖、全倉非 DB、隔離 PG 16.2 `tests/db/full_v1_execution/`、靜態/衛生/前端回歸全數通過（PG 暫存目錄於退出時已自動停止並刪除）；`services/`、`db/` 未見舊 `advance_execution` 或 `InMemoryWorkbenchRepository` | `/tmp/v/bin/python -B -m pytest -p no:cacheprovider -v tests/workbench_service_test.py tests/full_v1/execution tests/full_v1_application_views`（exit 0，`105 passed, 886 warnings, 10 subtests passed in 27.00s`）；`/tmp/v/bin/python -B -m pytest -p no:cacheprovider -q tests --ignore=tests/db`（exit 0，`2886 passed, 942 warnings, 267 subtests passed in 54.37s`）；隔離 PG 16.2 `/tmp/v/bin/python -B -m pytest -p no:cacheprovider -v tests/db/full_v1_execution/`（exit 0，`23 passed, 355 warnings in 46.29s`）；`python3 -B scripts/validate_repository.py`（exit 0）、`python3 -B scripts/eng09_preflight.py --env-file .env.example --example`（exit 0）、`python3 -B scripts/check_secret_hygiene.py`（exit 0）、`node tests/workbench_frontend_test.cjs`（exit 0，11/11）、`node tests/prototype-regression.cjs`（exit 0，18/18）、`git diff --check`（exit 0） | **未驗**：`tests/db/full_v1_integration` 與 `tests/db/full_v1_recovery`（待 push 更新 PR #105 後由 hosted CI `db-repository-tests` 覆蓋）；瀏覽器 E2E；真實外部渠道與部署 |

## 2026-12-20 獨審退修修復與驗證紀錄（基於 `3fd95369e562bec467fe9be382a61b91609ee695` / PR #105）

本輪切回 `antigravity2/fv1-execution`（`3fd95369e562bec467fe9be382a61b91609ee695`，與 `origin/antigravity2/fv1-execution` 及 PR #105 head 一致；未 rebase/reset/amend/強推；保留上方全部歷史證據）。所有修改嚴格限於 `write_scopes` 內。

- **Finding 根因**：兄弟合法 `submission_ref`／`operation_ref`／`dispatch_ref` → `listing_id` 映射遭 `_extract_verified_probe_ref`（僅回最終 ID、忽略送件編號）與 `_resolve_unverified_ref_conflict` 的 `case_cross` 誤判釋放 `P`；且 `_apply_verified_correlation_repairs` 於 postcondition／correlation 驗證通過前即持久化 `execution.correlation_verified` 改綁，導致偽冒方 `WEB` 跨任務寫入完成證據（`evidence.external_ref=P`），兄弟 `PARTNER` 卡死於 `VERIFYING`/`OPERATION_CORRELATION_MISMATCH`。
- **修正**：
  1. `services/execution/policy.py`：新增 `extract_submission_ref`（一致核對 `submission_ref`、`operation_ref`、`dispatch_ref`）；`extract_task_correlation_context` 於 Pass 1/2 納入 `execution.correlation_verified.mapped_external_references` 與 `execution.inbound_event_applied`（`outcome="SUCCEEDED"`，含 `submission_ref` → `external_ref` 映射）之權威歸屬與兄弟 `other_task_external_refs`。
  2. `services/execution/engine.py`、`tests/full_v1/execution/memory.py`：`process_inbound_event` 透過 `policy.extract_submission_ref` 持久化 `applied_payload["submission_ref"]`，使 `operation_ref`/`dispatch_ref`/`submission_ref` 均納入兄弟隔離。
  3. `services/execution/worker.py`：
     - 新增 `_ProbeCorrelationClaim` 並以 `_extract_verified_probe_claim` 取代 `_extract_verified_probe_ref`，核對完整 `submission_ref`/`operation_ref`/`dispatch_ref`/`listing_id` 映射與一致性，建立完整 `all_refs` 集合。
     - `_resolve_unverified_ref_conflict` 強制要求 `sib_claim.all_refs.isdisjoint(target_claim.all_refs)`，並對 `Succeeded` 兄弟加上 `policy._verify_operation_correlation` 一致性防護，禁止因最終 ID 不同而釋放仍屬兄弟的送件編號。
     - `_append_correlation_verified` 支援寫入 `mapped_external_references`。
     - 以先驗證再持久化之 `_check_and_project_correlation_repairs` + `_persist_verified_correlation_repairs` + `_evaluate_pending_unknown_correlation` 取代 `_apply_verified_correlation_repairs`；`_commit_observation` 僅在投影後 `Pending` 無 correlation 錯誤或 `Succeeded` 通過完整 `verify_completion_postcondition` 時，才實際寫入 `execution.correlation_verified`；`Succeeded` P1-A 修復與 `execution.verified` 同步寫入 `mapped_external_references`／`submission_ref`。

### 驗證對照表（依 §0.7）

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現（`3fd95369`）→ 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| P1 新反例：兄弟合法 `submission_ref`/`operation_ref`/`dispatch_ref` → `listing_id` 映射遭誤判釋放 `P` 並於驗證前持久化改綁 | `services/execution/worker.py::_ProbeCorrelationClaim`/`_extract_verified_probe_claim`/`_resolve_unverified_ref_conflict`/`_append_correlation_verified`/`_check_and_project_correlation_repairs`/`_persist_verified_correlation_repairs`/`_evaluate_pending_unknown_correlation`/`_commit_observation`；`services/execution/policy.py::extract_submission_ref`/`extract_task_correlation_context`；`services/execution/engine.py`；`tests/full_v1/execution/memory.py` | **舊版（`3fd95369`）Probe**：`bare_P` 與 `with_listing_P` 皆重現 `correlation_verified_count=2`、`web_0110=DONE`（`evidences=[('WEB', P)]`）、`partner_0111=VERIFYING`、`partner_0112=VERIFYING`（`OPERATION_CORRELATION_MISMATCH` x2）、`Work=VERIFYING`；對照 `control` 為 `DONE/DONE/COMPLETED`。**修正版 Probe**：`bare_P` 與 `with_listing_P` 皆回 `web_0110=UNKNOWN`（`correlation_verified_count=0`、`WEB` 0 證據、原因 `['EXTERNAL_REF_MISMATCH', 'OPERATION_CORRELATION_MISMATCH']`）、`partner_0111=DONE`（`evidence.external_ref='listing-partner-123'`）、`web_0112=DONE`（`evidence.external_ref=W`）、`final_work=COMPLETED`、`dispatch_counts=(1,1)`；`control` 維持 `DONE/DONE/COMPLETED` | `/tmp/v/bin/python -B` Probe（exit 0）；`tests/full_v1/execution/test_execution_policy.py::test_extract_submission_ref_and_mapped_correlation_ownership`；`tests/full_v1/execution/test_execution_worker_and_lifecycle.py::test_sibling_submission_to_listing_mapping_protects_submission_ref_and_persists_only_after_verify`（5 種偽冒變體 × 雙查核順序、正例對照、validate-before-persist、合法映射版 P1-B × 雙順序、inbox `operation_ref→listing_id` 映射）；PG 16.2：`tests/db/full_v1_execution/test_inbox_schedule_and_obligations.py::test_sibling_submission_to_listing_mapping_protects_submission_ref_in_pg` | 隔離 PG 16.2 以私有 Unix socket（`listen_addresses=''`）與 `eng02_test_app_user`（`app_role` RLS）執行；未測真實外部 OTA 渠道 |
| 完整回歸、靜態、衛生、前端與舊入口查核 | 本輪修改之 7 檔 + `specs/full_v1/execution/README.md` | 目標單元/視圖、全倉非 DB、隔離 PG 16.2 `tests/db/full_v1_execution/`、靜態/衛生/前端回歸全數通過（PG 暫存目錄於退出時已自動停止並刪除）；`services/`、`db/` 未見舊 `advance_execution`、`InMemoryWorkbenchRepository`、`__getattr__`、`_called_from_tests` | `/tmp/v/bin/python -B -m pytest -p no:cacheprovider -v tests/workbench_service_test.py tests/full_v1/execution tests/full_v1_application_views`（exit 0，`107 passed, 1051 warnings, 22 subtests passed in 29.66s`）；`/tmp/v/bin/python -B -m pytest -p no:cacheprovider -q tests --ignore=tests/db`（exit 0，`2888 passed, 1107 warnings, 279 subtests passed in 56.16s`）；隔離 PG 16.2 `/tmp/v/bin/python -B -m pytest -p no:cacheprovider -v tests/db/full_v1_execution/`（exit 0，`24 passed, 377 warnings in 49.15s`）；`python3 -B scripts/validate_repository.py`（exit 0）、`python3 -B scripts/eng09_preflight.py --env-file .env.example --example`（exit 0）、`python3 -B scripts/check_secret_hygiene.py`（exit 0）、`node tests/workbench_frontend_test.cjs`（exit 0，11/11）、`node tests/prototype-regression.cjs`（exit 0，18/18）、`git diff --check`（exit 0）、舊入口 grep（0 matches） | **未驗**：`tests/db/full_v1_integration` 與 `tests/db/full_v1_recovery`（待 push 更新 PR #105 後由 hosted CI `db-repository-tests` 覆蓋）；瀏覽器 E2E；真實外部渠道與部署 |

## 2026-12-20 獨審退修修復與驗證紀錄（基於 `5fb8e256f64cf8dd69e2e72554628c47228f51f7` / PR #105）

本輪切回 `antigravity2/fv1-execution`（`5fb8e256f64cf8dd69e2e72554628c47228f51f7`，與 `origin/antigravity2/fv1-execution` 及 PR #105 head 一致；未 rebase/reset/amend/強推；保留上方全部歷史證據）。所有修改嚴格限於 `write_scopes` 內。

- **Finding 根因**：`services/execution/worker.py::_extract_verified_probe_claim` 未對 `Succeeded` 探測呼叫完整 `policy.verify_completion_postcondition`，導致兄弟 `PARTNER` 回傳缺失／過期 `source_revision` 或未通過後置條件（如 `observed_sales_state="SUBMITTED"`）時仍可通過提取並由 `case_cross` 釋放 `P` 給偽冒 `WEB` 作完成證據；TX2 `_check_and_project_correlation_repairs` 亦未重驗兄弟的來源版本、後置條件與擬修正關聯上下文。
- **修正**（`services/execution/worker.py`）：
  1. 新增 `_verify_succeeded_probe_postcondition` 統一目標與兄弟 `Succeeded` 後置條件驗證（來源帳號、環境、頻道、來源版本、業務狀態、與投影關聯，並直接傳入 `result.data` 保留非 Mapping payload 檢核）。
  2. `_extract_verified_probe_claim` 對 `Succeeded` 強制通過 `_verify_succeeded_probe_postcondition(..., expected_external_ref=anchor_ref)` 才回傳 claim，否則 fail-closed 回 `None`（同時保留合法 `submission_ref -> listing_id` 映射與 `Pending` P1-B 修復）。
  3. `_resolve_unverified_ref_conflict` 接收 `connector` 並將 `bound_info`／`connector` 傳入目標與兄弟之 `_extract_verified_probe_claim`，且於記憶體內暫存 `probe_result`／`connector` 供 TX2 重驗（不序列化至 `execution.correlation_verified`）。
  4. `_check_and_project_correlation_repairs` 補齊 `superseded_external_reference` 當前實況與歸屬核對，並對每個非目標兄弟重查最新 `task`/`binding_context`/`reconciliation_context`、重驗 connector 綁定及投影後 `Succeeded` 完整後置條件或 `Pending` 關聯；`_commit_observation::_verify_succeeded` 改共用 `_verify_succeeded_probe_postcondition`。

### 驗證對照表（依 §0.7）

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現（`5fb8e256`）→ 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| P1 新觸發：兄弟 `Succeeded` 查核缺失／過期來源版本或後置條件未通過仍釋放 `P` | `services/execution/worker.py::_verify_succeeded_probe_postcondition`/`_extract_verified_probe_claim`/`_resolve_unverified_ref_conflict`/`reconcile_task`/`_check_and_project_correlation_repairs`/`_commit_observation` | **舊版（`5fb8e256`）Probe**：`missing_rev`、`stale_rev`、`bad_sales_state` 三案皆重現 `web_0110=DONE cv=2 evs_0110=[('WEB', True)] partner_0111=VERIFYING web_0112=DONE partner_0113=VERIFYING work=VERIFYING dispatch=(1,1)`；`control` 為 `web_0110=UNKNOWN cv=0 evs_0110=[] partner_0111=DONE web_0112=DONE partner_0113=DONE work=COMPLETED dispatch=(1,1)`。**修正版 Probe**：`missing_rev`、`stale_rev`、`bad_sales_state`、`control` 四案皆為 `web_0110=UNKNOWN cv=0 evs_0110=[] partner_0111=DONE web_0112=DONE partner_0113=DONE work=COMPLETED dispatch=(1,1)`（最終證據固定 `WEB=W, PARTNER=P`） | `/tmp/v/bin/python -B` Probe（exit 0）；`tests/full_v1/execution/test_execution_worker_and_lifecycle.py::test_sibling_submission_to_listing_mapping_protects_submission_ref_and_persists_only_after_verify`（新增 §6：5 種無效兄弟 `Succeeded` 變體 × 雙查核順序、正例對照、`Pending` 目標遇無效兄弟、`case_self` P1-B 遇無效兄弟與恢復、TX2 `_check_and_project_correlation_repairs` 直接拒收）；PG 16.2：`tests/db/full_v1_execution/test_inbox_schedule_and_obligations.py::test_invalid_sibling_succeeded_probe_cannot_release_ref_in_pg`（3 變體 × 雙順序 + 每次新建 repo/worker 重啟語意） | 隔離 PG 16.2 以私有 Unix socket（`listen_addresses=''`）與 `eng02_test_app_user`（`app_role` RLS）執行；未測真實外部 OTA 渠道 |
| 完整回歸、靜態、衛生、前端與舊入口查核 | `services/execution/worker.py`、`tests/full_v1/execution/test_execution_worker_and_lifecycle.py`、`tests/db/full_v1_execution/test_inbox_schedule_and_obligations.py`、`specs/full_v1/execution/README.md` | 目標單元/視圖、全倉非 DB、隔離 PG 16.2 `tests/db/full_v1_execution/`、靜態/衛生/前端回歸全數通過（PG 暫存目錄已自動停止並刪除）；`services/execution/`、`services/workbench/`、`db/` 未見舊 `advance_execution`、`InMemoryWorkbenchRepository`、`__getattr__`、`_called_from_tests`（`services/authorization/repository.py:20` 為既有非執行模組 `def __getattr__`） | `/tmp/v/bin/python -B -m pytest -p no:cacheprovider -v tests/workbench_service_test.py tests/full_v1/execution tests/full_v1_application_views`（exit 0，`107 passed, 1271 warnings, 41 subtests passed in 33.12s`）；`/tmp/v/bin/python -B -m pytest -p no:cacheprovider -q tests --ignore=tests/db`（exit 0，`2888 passed, 1327 warnings, 298 subtests passed in 55.75s`）；隔離 PG 16.2 `/tmp/v/bin/python -B -m pytest -p no:cacheprovider -v tests/db/full_v1_execution/`（exit 0，`25 passed, 443 warnings in 53.80s`）；`python3 -B scripts/validate_repository.py`（exit 0）、`python3 -B scripts/eng09_preflight.py --env-file .env.example --example`（exit 0）、`python3 -B scripts/check_secret_hygiene.py`（exit 0）、`node tests/workbench_frontend_test.cjs`（exit 0，11/11）、`node tests/prototype-regression.cjs`（exit 0，18/18） | **未驗**：`tests/db/full_v1_integration` 與 `tests/db/full_v1_recovery`（待 push 更新 PR #105 後由 hosted CI `db-repository-tests` 覆蓋）；瀏覽器 E2E；真實外部渠道與部署 |

## FV1-EXECUTION-TOOLS｜UCV-05 開發接續紀錄

依據為 `20d55580c830a55f6616b92825ba7850fe0ca8d8` 的 UCV-05、ADR 0007–0009。
保留 #27 歷史與 #281、#296 成果。起點 `f8e4962b6d3b697ebe5066bcfba9282c88c42a6c`，
同步 #312 後的 dev 為 `aca588979459d56cce566f690c4edcae1969a5d7`。
本節記錄開發檢查，未交審。追溯 FV1-EXECUTION、FV1-BOOKING、FV1-AFTERCARE、
ENG-01、ENG-03、ENG-05、AOH-03、AOH-05、AOH-06，涵蓋 F05、F06、F07、F10，
V1-AT-008–009、013–017、020–036、043、046、058 及 UCV-AT-003、005–006 的相關邊界。

| 驗收項與觸發 | 實作與可重跑案例 | 結果與缺件 |
| --- | --- | --- |
| context_policy，重複位置、用途不符、跨渠道讀取 | `services/conversations/context.py` 拒絕衝突位置及收據，排除送達事件與其他用途來源。`services/execution/travel_tools.py::replay_messages` 用正式 replay 的有效來源及閱覽授權與本案事件取交集，僅解析去識別文字。 | `python -m pytest -q tests/full_v1/booking/test_agent_context.py` 在重現提交 `06f5f6db176151836f3e69dfcd41e049c1dedc61` 失敗 2、通過 14，exit 1。修正 `0770adae9c95a8c1f5004870dc3047f98d49ec02` 通過 16，exit 0。正式 PG 覆蓋見 `tests/db/full_v1_execution/test_agent_replay.py`，待跑。 |
| trusted_execution，模型帶入權限、讀取時換帳號、售後撤權 | `ResponsesModel` 接注入的 Responses client，`gateway_tools` 與模型共用 AgentOutput 1.1。模型僅取得訊息與提案、收據存在旗標。伺服器 current 必須重讀授權投影及渠道能力，read_text 僅讀本地去識別內容。`ReadTools` 依服務端 QuoteRequest 重新查價與庫存，知識查詢沿用 knowledge.search。`services/aftercare/thread_tools.py::submit_remedy` 只接受服務端選定的試算，沿用 Aftercare._claim、原付款途徑及原鍵，在同一交易核對雙重歸屬、授權和期限。 | `tests/full_v1/execution/test_travel_tools.py` 9 項、`tests/full_v1/aftercare/test_thread_tools.py` 3 項含合法及拒絕情境。SDK、內容讀取與供應商為合成邊界。未新增依賴，無正式模型帳號、版本及費用驗證。 |
| operation_once，逾時、重啟與跨渠道補查 | #316 的 run_turn 是唯一預定接入點，傳入 model 與 read_tool。PENDING 等待，UNKNOWN 查原鍵。售後採既有 remedy_action 與 execution_task，撤權在外呼前回滾。`tests/db/full_v1_aftercare/test_thread_tools_pg.py` 核對回滾、UNKNOWN 重播與 submit 次數。 | #316 尚未整合。共享 AgentOutput 未定義改期、取消與退款，check_tool_result 限 book。待共享契約 owner 協調後才可將售後試算、操作及收據投影接到同一入口。不得借用訂位確認。PG 並發、實際呼叫與收據未驗。 |
| durable_gap，等待、排程、撤回、故障復原、交接 | 既有 ExecutionWorker 的 tick_work、run_due_schedules、reconcile_task 保留工作狀態、租約與查核。`tests/full_v1/execution/test_execution_worker_and_lifecycle.py` 覆蓋故障後不重送、排程重驗及證據不足。`test_conversation_ownership.py` 覆蓋晚到回覆與人工接續。 | 已知缺口為跨領域收據契約與模型入口整合。尚無證據顯示需替換耐久執行器，未新增 Temporal 或渠道專用流程。供應商收到聯絡、受理、完成、查證與送達須分別保留證據。 |

### 檢查環境與界線

Linux、Python 3.12.3、pytest 8.3.4、Node 24.22.3。下列程式版本為
`891a0a975733a348a065280f16e77a4fe512ba71`，本機 Python 使用 `/tmp/aftercare2env/bin/python`。
下列紀錄不代表候選 CI 或 merge 驗收。

- `python -m pytest -q --disable-warnings tests/full_v1/{aftercare,booking,execution,contracts,authorization,conversations} tests/full_v1/test_conversation_{ownership,knowledge}.py` 通過 771，exit 0。
- `python -m pytest -q --disable-warnings tests/db/full_v1_{booking,execution,aftercare} -rs` 略過 206，exit 0。缺 ENG02_ADMIN_DATABASE_URL／DATABASE_URL，VM 未啟動資料庫。
- 隔離 git archive 副本加入 #316 `8a920bfe2a3c1fe66858f276f51e412686834bfb` 的 agent.py 與 test_agent_orchestration.py，執行 `python -m pytest -q tests/full_v1/booking/test_agent_orchestration.py` 通過 34，exit 0。只驗相容性，未改該候選。
- `python3 scripts/validate_repository.py`、`python3 scripts/check_secret_hygiene.py`、`python3 scripts/eng09_preflight.py --env-file .env.example --example`、`python scripts/full_v1_inventory.py`、`python -m unittest discover -s tests/full_v1/inventory -v`、`node tests/prototype-regression.cjs`、`node tests/workbench_frontend_test.cjs`、`git diff --check origin/dev...HEAD` 均 exit 0。
- [程式錨點 hosted run](https://github.com/ajoe734/travel-ai-platform/actions/runs/50725714865) 待結果。未執行瀏覽器、真實 SDK、金流、供應商、真實總機及部署，正式整合與外驗交 VOICE-E2E-TRAVEL-01。
- `python -m pytest -q --disable-warnings tests --ignore=tests/db` 通過 3525、失敗 24，exit 1。以未改動起點 f8e4962 的 git archive 執行 `python -m pytest -q --disable-warnings tests/full_v1/voice/gateway_contract` 通過 32、失敗 24，exit 1。兩次 FAILED 測試名稱排序後 diff exit 0。首個錯誤為 Voice Gateway 重用 operation 時找不到快取收據。需由 connectors 寫入者核對，未改範圍外檔案。

### 2026-12-21 續驗｜trusted_execution 查價途中撤權

重現提交 `e78b76658850475c1d026cefd5e0883a51a7a9bd` 沿用
`c95599ffc8b1cf4c25f2c31195f3328d65fb89bd` 的程式。在伺服器選定方案、價格回傳、
場次回傳後分別撤權，最終雖拒絕報價，仍多發出 3、2、1 次查詢。
修正提交 `a38a64c040f9fc4fcae3563cebc0bed6d5b24902` 由
`services/execution/travel_tools.py::ReadTools` 將當前授權重讀函式傳給
`services/fulfillment/quote_availability.py::QuoteCatalog.refresh` 與 `read_inventory`。
每次外部查價、查庫存及查共用資源前重驗，最後一次查詢完成後仍檢查授權及報價期限。
`test_quote_stops_before_next_read_on_revocation` 追蹤合成接入端的實際呼叫順序，
含最後一筆回傳時撤權與全程有效的對照。未變更其他呼叫端的授權來源。

沿用上節環境與命令，以下為修正提交的本機結果，無真實供應商或正式驗收。

- `python -m pytest -q tests/full_v1/execution/test_travel_tools.py --tb=short --disable-warnings` 重現版通過 11、失敗 3，exit 1。修正版通過 14，exit 0。
- 上節六目錄及 ownership、knowledge 回歸通過 776，exit 0。三個 DB 目錄仍缺連線，略過 206，exit 0。隔離副本沿用 #316 相同兩檔，`python -m pytest -q --disable-warnings tests/full_v1/booking/test_agent_orchestration.py tests/full_v1/execution/test_travel_tools.py` 通過 48，exit 0，兩套測試分別執行。
- 全倉非 DB 通過 3530、失敗 24，exit 1。另以 dev `aca588979459d56cce566f690c4edcae1969a5d7` 的 git archive 跑上節 gateway_contract 命令，通過 32、失敗 24，exit 1。兩邊以 `grep '^FAILED ' | sort` 比對，diff exit 0，仍見 `RECEIPT_MISSING`。
- 上節 validate_repository、check_secret_hygiene、eng09_preflight、full_v1_inventory、inventory unittest（11 項）、兩個 Node 檢查、git diff --check 均 exit 0。
- #316 仍開啟，舊版 hosted 50725714865、50725893595 仍排隊。共享 AgentOutput 與 check_tool_result 的售後限制未變，operation_once 與跨渠道收據整合仍待協調。未修改共享契約、未交審。

### 2026-12-21 續驗｜context_policy 讀取文字期間撤權

程式基線 `6666800edc85525a70c3e071b2230d3d892e8dba`。在語音回合解析 LINE 文字時撤回來源授權，
或更新 owner epoch，舊版仍會將文字傳給模型。重現提交
`15f16f937bffb9fee91b41b8c9a83b0b787e4105` 執行
`python -m pytest -q tests/full_v1/execution/test_travel_tools.py -k rechecks_visibility --tb=short`，
2 失敗、1 通過、14 未選，exit 1。修正 `05019382e49499cf94e5ee5005c06c61318b06be` 在
`services/execution/travel_tools.py::ResponsesModel` 序列化後另開短交易，比對當前上下文，
透過 `_message_refs` 再查來源與閱覽權，確認事件對應的文字參照未變。模型 I/O 在交易外，
無法撤回已送出的請求。移除 -k 篩選並加 --disable-warnings，17 通過，exit 0。
兩種失效情境均未呼叫模型，有效對照只呼叫一次。

- 沿用上節環境與命令，修正提交六目錄與 ownership、knowledge 共 779 通過，exit 0。三個 DB 目錄 206 略過，exit 0。validate_repository、check_secret_hygiene、eng09_preflight、full_v1_inventory、inventory unittest、兩個 Node 檢查及 git diff --check 均 exit 0。
- `14b199c0582df06e9798184d80df8cd0cef17946` 擴充 `tests/db/full_v1_execution/test_agent_replay.py`，以另一條 app_role 連線在解析中提交撤權。該檔 `python -m pytest -q -rs --disable-warnings` 缺 PG 連線，1 略過，exit 0，未驗資料庫行為。
- 同一版本隔離副本加入上節 #316 兩檔，兩套測試 51 通過，exit 0。另在副本的 run fixture 以 ResponsesModel 取代直接 return output，注入合成 SDK 回傳、history 事件、文字和 _snapshot 當前上下文，單跑 test_line_voice_and_timeout 通過 1，exit 0。模擬訂位逾時後換渠道查原鍵，首送及補查各一次。此為隔離實驗，未變更 #316 或將它納入本分支。
- 修正提交 0501938 全倉非 DB 3533 通過、24 失敗，exit 1，與 aca5889 的 gateway_contract 比對 FAILED 名單 diff exit 0。仍見 RECEIPT_MISSING。
- 檢查期間 dev 合入 #310 語音主線綁定，普通合併 `13ddc093a2ac2abb2fcf60b935d97b6ca831f53b` 後，本卡 `99fd1c427b0e38e762822bbb5f89d159128faed5` 重跑上述範圍回歸 779 通過，exit 0。三個 DB 目錄另加 tests/db/full_v1_voice/test_thread_binding.py，222 略過，exit 0。兩版分別跑 gateway_contract 各 32 通過、24 失敗，exit 1，同名比對 diff exit 0。同步後未再跑全倉。#316 仍開啟，共享售後提案及收據契約未變。未交審或執行真實外驗。

### 2026-12-21 續驗｜trusted_execution 檢索送出前撤權

基線 `f69cdecbc50882faf141d43f0e92d623144599b1`。重現提交
`6d8e0bce90cd50e6a90a5710f6c1d07067b777df` 在 scope_factory 內分別使渠道授權失效、
撤回 grant 或清空 DatasetMapping。三種情況原先都將旅客問題送到 retrieve 一次。
`python -m pytest -q tests/full_v1/execution/test_travel_tools.py -k knowledge_rechecks --tb=short --disable-warnings`
失敗 3、通過 1、未選 17，exit 1。修正提交 `e7e76b5d2479afb284444a362ab821ffe8a55cfc`
在 `services/execution/travel_tools.py::ReadTools` 的 retrieve 前重讀 KnowledgeAccess、
重驗有效期、比對授權快照與當前渠道上下文。沿用 knowledge.search 的回傳檢查。
移除 -k 篩選後 21 通過，exit 0。上述拒絕案例外呼均為零，合法對照僅一次。
測試使用合成授權、範圍工廠與檢索接入端，已送出的請求無法撤回。

沿用「檢查環境與界線」命令及環境，以下均為修正提交的本機結果。

- 六目錄及 ownership、knowledge 回歸 783 通過，exit 0。三個 DB 目錄因缺連線 206 略過，exit 0。靜態檢查、inventory unittest、兩個 Node 檢查與 git diff --check 均 exit 0。
- 全倉非 DB 3537 通過、24 失敗，exit 1。dev `13ddc093a2ac2abb2fcf60b935d97b6ca831f53b` 隔離副本的 gateway_contract 32 通過、24 失敗，exit 1，仍見 RECEIPT_MISSING。兩邊 FAILED 名單排序後 diff exit 0。
- 同上節 #316 隔離副本兩套測試合計 55 通過，exit 0。#316 仍 OPEN，未併入 run_turn。共享售後提案與收據限制未解。未驗 hosted、真實整合或部署，未交審。

### 2026-12-21 續驗｜operation_once 跨渠道重新試算

基線 `80ccda6cb0d52ba12d154cf065406cba338f3953`。LINE 取消逾時後，語音渠道
以同一旅客、訂單與內容取得新試算。靜態定位如下。

- `services/aftercare/service.py::Aftercare._claim` 依 business_key 讀回既有動作並比對 business_hash。命中時回傳原 id 與狀態，execute 不呼叫 provider。
- 原 `services/aftercare/thread_tools.py::_ThreadAftercare._claim` 同時要求 p.id 等於 a.preview_id 及本次 preview。新試算 ID 不同，查詢必為空，會拒絕原操作。
- 回歸案例 `5cfd1d3906f0f586af26dd43b34747688f3a5598` 的 `tests/db/full_v1_aftercare/test_thread_tools_pg.py` 使用正式 store_transaction、session_grant 與 Aftercare，外部來源及供應商為合成資料。斷言語音渠道未授權時拒絕，授權後查回原 UNKNOWN，改費用同鍵拒絕，資料庫保留一筆且只呼叫 submit 一次。`python -m pytest -q -rs tests/db/full_v1_aftercare/test_thread_tools_pg.py --disable-warnings` 略過 1，exit 0。缺 ENG02_ADMIN_DATABASE_URL／DATABASE_URL，未能動態重現。
- 修正 `9545529fd70a0f3232897322dadece920b131fbf` 只在原服務判定重播後允許同 tenant、同 Work 的本次試算，重驗原鍵、明示的 replay_of、完整試算摘要及現行授權。首次送出仍綁原 preview_id。既有動作與批准不變，未新增執行器。此路徑僅讀取既有狀態，UNKNOWN 的供應商查核仍由原 reconcile 處理。

沿用「檢查環境與界線」環境與命令。修正版本售後 28 通過、上述 PG 案例 1 略過，exit 0。
六目錄與 ownership、knowledge 合計 783 通過，三個 DB 目錄 206 略過，均 exit 0。
validate_repository、full_v1_inventory、inventory unittest（11 通過）、check_secret_hygiene、
eng09_preflight、兩項 Node 檢查及 git diff --check 均 exit 0。PG 行為待 hosted 實測。

`python -m pytest tests --ignore=tests/db -q --disable-warnings --tb=short` 通過 3537、失敗 24，
exit 1。dev `13ddc093a2ac2abb2fcf60b935d97b6ca831f53b` 隔離副本僅跑
`tests/full_v1/voice/gateway_contract`，通過 32、失敗 24，exit 1。兩版 FAILED 名單排序後
diff exit 0，仍見 RECEIPT_MISSING。#316 `8a920bfe2a3c1fe66858f276f51e412686834bfb`
仍 OPEN。共用 AgentOutput、check_tool_result 尚未支援售後提案與收據，待 Supervisor 協調。
context_policy、trusted_execution、durable_gap 既有未驗項沿用上節。未驗 hosted、真實整合或部署。

### 2026-12-21 續驗｜context_policy、operation_once 同版提案的交易歸屬

基線 `dd4e24c38ee0af1ba6af0367a9ac71fe05c77643`。原本每筆收據通過
`check_tool_result` 後，`services/conversations/context.py::_accepted_receipts`
只檢查 task 與 business_key 互相對應。兩者同時換掉時，同一 proposal 與
proposal_revision 仍會指向兩筆交易。修正後在目前可見的收據內核對該版提案的唯一
task，沿用原 task 對 business_key、request_hash 的檢查。這只驗證投影一致性，
不能據此推論供應商實際只收到一次請求。

- `e8b0d0ba83bfbe5aa44211e533e79643977849ec` 執行 `python -m pytest -q tests/full_v1/booking/test_agent_context.py -k accepted_proposal_revision --tb=short`，2 失敗、2 通過，exit 1。相同摘要與更換摘要兩種衝突都未拒絕。
- `acb748364df36e7706328e1ba98258ac0b209600` 執行 `python -m pytest -q tests/full_v1/booking/test_agent_context.py --disable-warnings`，20 通過，exit 0。合成收據逐筆合法，兩種順序合併皆拒絕衝突。原筆 UNKNOWN 後補查成功、獨立提案皆保留兩張收據。
- 同修正版沿用「檢查環境與界線」命令。六目錄與 ownership、knowledge 787 通過，三個 DB 目錄 206 略過（缺連線），均 exit 0。靜態檢查、inventory unittest、兩項 Node 檢查與 git diff --check 均 exit 0。#316 隔離副本合跑 test_agent_orchestration.py 和 test_travel_tools.py 共 55 通過，exit 0。
- 同修正版 `python -m pytest tests --ignore=tests/db -q --disable-warnings --tb=short` 3541 通過、24 失敗，exit 1。dev `13ddc093a2ac2abb2fcf60b935d97b6ca831f53b` 隔離副本只跑 tests/full_v1/voice/gateway_contract，32 通過、24 失敗，exit 1。兩份 FAILED 清單排序後 diff exit 0，皆見 RECEIPT_MISSING，待 connectors owner 核對。
- trusted_execution 與 durable_gap 未驗項沿用前節。#316 `8a920bfe2a3c1fe66858f276f51e412686834bfb` 仍 OPEN，售後 AgentOutput、check_tool_result 仍待共用契約寫入者協調。未驗 hosted、真實服務或部署，未交審。

### 2026-12-21 續驗｜context_policy、operation_once 重建最新訂位收據

基線 `9abde7253b4cccf8814706329596b10ff2642373` 的 build_agent_context 保留每張收據。
#316 `8a920bfe2a3c1fe66858f276f51e412686834bfb` 的 View 要求每個任務只提供最新觀察，
其測試以 writes[-1] 模擬。原分支沒有從儲存重建此投影的入口。本輪新增讀取能力，
未修改 #316，也未將它接入正式渠道。多個不同任務仍由服務端決定查詢範圍。

- 程式與測試 `eeb278fe69385a037d43636c796a6fc61978973f`。在原 store_transaction 呼叫
  `services/conversations/context.py::read_booking_receipts`，鎖主線、核對現行 BOOK grant。
  `db/repository/execution_repository.py::booking_receipt_history` 使用 migration 0015、0005
  的 conversation_event 和 outbox_event，以 tenant、Thread、事件、task 關聯，限定 Case、
  Work 與主線版本。缺少或重複 Thread.ToolResult 時停止，避免退回舊的 UNKNOWN。
  依主線序號及內容摘要核對原 binding、提案與操作，所有可見歷程通過檢查後才按 task
  保留最後一筆。無外呼、無新執行器，不將供應商受理推論為完成。
- 測試 `tests/full_v1/booking/test_agent_context.py::test_latest_booking_receipt_projection`
  涵蓋 UUID 逆序、跨渠道、其他旅客與資源、缺列、重複、錯置、舊版本與提案衝突。
  `tests/db/full_v1_execution/test_agent_replay.py::test_booking_receipt_restart_and_revocation`
  以合成事件經正式 repository 寫入，檢查換連線及撤權。缺 ENG02_ADMIN_DATABASE_URL／DATABASE_URL，
  此案例略過，尚無 PostgreSQL 通過證據。
- 沿用「檢查環境與界線」的 #316 隔離副本做相容性測試。在 test_line_voice_and_timeout
  的 for event, row 迴圈前加入下列斷言，測試檔與 tests/full_v1/execution/test_travel_tools.py
  合跑 55 通過，exit 0。使用實際 run_turn 產生的事件與 outbox payload，儲存與供應商為模擬。

```python
    from services.conversations.context import _latest_booking_receipts
    b = dict(state["view"].binding, thread_revision=state["history"]["revision"])
    assert _latest_booking_receipts(b, zip(state["history"]["events"][3:], writes, strict=True)) == [ScopedReceipt(b, **writes[-1])]
```

同一程式版本沿用「檢查環境與界線」命令。六目錄與 ownership、knowledge 共 798 通過，
三個 DB 目錄 207 略過，均 exit 0。validate_repository、check_secret_hygiene、eng09_preflight、
full_v1_inventory、inventory unittest、兩項 Node 檢查與 git diff --check 均 exit 0。
`python -m pytest tests --ignore=tests/db -q --disable-warnings --tb=short` 通過 3552、失敗 24，
exit 1。dev `13ddc093a2ac2abb2fcf60b935d97b6ca831f53b` 隔離副本只跑
tests/full_v1/voice/gateway_contract，通過 32、失敗 24，exit 1。兩份 FAILED 清單排序後
diff exit 0，均見 RECEIPT_MISSING，仍待 connectors 寫入者核對。

trusted_execution、durable_gap 既有未驗項沿用前節。#316 仍 OPEN，待合入後串接唯一
run_turn。共用 AgentOutput 與 check_tool_result 的售後契約待 Supervisor 協調。
未驗 hosted、真實 SDK、供應商、瀏覽器與部署，未交審。

### 2026-12-21 續驗｜operation_once 補查不得改寫受理快照或重開終態

基線 `235a966b18ce0061c5d42a55ecddd74fa17fc0e4`，程式與測試
`5047603d865bb5eaa845b4b7fd7c42b997e96759`。#316
`8a920bfe2a3c1fe66858f276f51e412686834bfb` 的 run_turn 在 UNKNOWN 補查時取用
old.accepted、old.operation，record 以新 attempt 寫回原快照。舊投影只比對 task、鍵與
request_hash，單筆符合 check_tool_result 的後續觀察仍可置換提案、版次或政策，
也可將 SUCCEEDED／FAILED 退回 UNKNOWN。

- services/conversations/context.py 的 _latest_booking_receipts 在可見範圍內按主線序號
  核對同 task 的 accepted 與 operation，終態後拒收新觀察。此檢查只適用有序訂位歷程，
  不限制通知重試。原鍵多次查核仍未知時保留最新收據。
- 沿用「檢查環境與界線」環境。`python -m pytest -q tests/full_v1/booking/test_agent_context.py -k booking_history --tb=short --disable-warnings`
  舊版 5 失敗、1 通過，exit 1，均為未拒絕矛盾歷程。修正後移除篩選執行整檔 37 通過，
  exit 0。以合成主線和 outbox 輸入正式投影。依前節重跑 #316 隔離驗證 55 通過，exit 0。
- 六目錄與 ownership、knowledge 共 804 通過，三個 DB 目錄 207 略過，均 exit 0。
  缺 ENG02_ADMIN_DATABASE_URL／DATABASE_URL。validate_repository、check_secret_hygiene、
  eng09_preflight、full_v1_inventory、inventory unittest、兩項 Node 檢查及 git diff --check 均 exit 0。
- `python -m pytest tests --ignore=tests/db -q --disable-warnings --tb=short` 3558 通過、24 失敗，
  exit 1。dev `13ddc093a2ac2abb2fcf60b935d97b6ca831f53b` 隔離副本跑
  tests/full_v1/voice/gateway_contract 為 32 通過、24 失敗，exit 1。FAILED 清單排序後
  diff exit 0，兩者均見 RECEIPT_MISSING。待 connectors 寫入者核對。

context_policy、trusted_execution、durable_gap 的整合缺口沿用前節。#316 仍 OPEN，
共用售後契約尚未擴充。未驗本版 hosted、瀏覽器、真實服務及部署，未交審。

### 2026-12-21 續驗｜context_policy 回放前核對原始事件

基線 `205525532bf273b1f209ac08d614dfef3bc42f04`，程式與測試
`e16d6ef4ba0936bf6a5be9d9d1c55d3b83d21f93`。conversation_repository.replay
按主體與案件核對來源授權，但精簡投影不含 work、consent、approval。當傳入的
latest_events 包含同案其他 Work、同意或批准事件時，舊 _message_refs 仍會解析文字。

- services/conversations/context.py 的 read_agent_events 在 store_transaction 內鎖定主線，
  依 PostgresIdentityLinkReader 核對當前 grant，透過 execution_repository.agent_event_envelopes
  讀取 replay 允許的原始事件，與 build_agent_context 共用 _is_message。
  services/execution/travel_tools.py 在讀文字及送模型前都重建可見集合。
- 沿用「檢查環境與界線」環境。將本版最小案例套至基線，
  `python -m pytest -q tests/full_v1/execution/test_travel_tools.py -k rechecks_envelope --tb=short --disable-warnings`
  三項未拒絕，exit 1。修正後移除篩選整檔 24 通過，exit 0。以合成 replay、事件列與
  身分讀取邊界呼叫正式 replay_messages。正式 grant、LINE 轉語音及撤權測試見
  tests/db/full_v1_execution/test_agent_replay.py，本機缺資料庫連線，未驗 PG 行為。
- 依前述命令重跑六目錄與 ownership、knowledge，807 通過，三個 DB 目錄 207 略過，
  均 exit 0。隔離加入 #316 `8a920bfe2a3c1fe66858f276f51e412686834bfb` 的 agent.py 和
  test_agent_orchestration.py，後者與 test_travel_tools.py 共 58 通過，exit 0。
  validate_repository、check_secret_hygiene、eng09_preflight、full_v1_inventory、
  inventory unittest、兩項 Node 檢查、git diff --check 均 exit 0。
- `python -m pytest tests --ignore=tests/db -q --disable-warnings --tb=short` 3561 通過、
  24 失敗，exit 1。dev `13ddc093a2ac2abb2fcf60b935d97b6ca831f53b` 隔離執行
  tests/full_v1/voice/gateway_contract，32 通過、24 失敗，exit 1。FAILED 清單排序後
  diff exit 0，兩者均見 RECEIPT_MISSING，待 connectors 寫入者核對。
- [程式錨點 hosted run](https://github.com/ajoe734/travel-ai-platform/actions/runs/50732098864)
  尚在排隊。trusted_execution、operation_once、durable_gap 整合缺口沿用前節。
  #316 尚未合入，售後共用契約待協調。未驗真實 SDK、供應商、瀏覽器與部署，未交審。

### context_policy｜可見訊息未變時也要核對主線版本

基線 `18de59452605af85fa364aeade232b9a5efc2538`，修正與測試
`6ea73bf0c60c1694246040b074da13d7395a6243`。若兩次讀取之間新增內部事件，
即使 current 回傳舊快照、可見文字參照也未改變，ResponsesModel 送出前仍須拒絕。
read_agent_events 在主線鎖內與 booking_receipt_history 共用
db/repository/execution_repository.py 的 assert_thread_revision。

- 沿用「檢查環境與界線」命令與環境。基線加入最小案例執行
  `python -m pytest -q tests/full_v1/execution/test_travel_tools.py -k checks_thread_revision --tb=short --disable-warnings`，
  版本前進未拒絕，1 失敗、1 通過，exit 1。修正後移除篩選，26 通過，exit 0。
  使用合成主線查詢結果與 SDK，驗證過期時零次呼叫、版本一致時一次。
- 六目錄與 ownership、knowledge 共 809 通過，exit 0。三個 DB 目錄 207 略過，
  exit 0，缺 ENG02_ADMIN_DATABASE_URL／DATABASE_URL。test_agent_replay.py 已加入
  真實 repository 寫入內部收據後新舊版本的對照，尚未驗證 PostgreSQL。
- 隔離加入 #316 `8a920bfe2a3c1fe66858f276f51e412686834bfb` 的兩個檔案，
  同跑 test_agent_orchestration.py 與 test_travel_tools.py，60 通過，exit 0。
  validate_repository、check_secret_hygiene、eng09_preflight、full_v1_inventory、
  inventory unittest、兩項 Node 檢查、git diff --check 均 exit 0。
- 全倉非 DB 加 `--tb=short` 為 3563 通過、24 失敗，exit 1。隔離 dev
  `13ddc093a2ac2abb2fcf60b935d97b6ca831f53b` 的 gateway_contract 為 32 通過、
  24 失敗，exit 1。排序 FAILED 清單的 diff exit 0，仍見 RECEIPT_MISSING。
  #316 尚未合入，售後 AgentOutput 與 check_tool_result 仍待共用契約寫入者協調。
  trusted_execution、operation_once、durable_gap 未完成整合，未驗真實模型、供應商、
  瀏覽器、部署或外部驗收。

### context_policy、trusted_execution｜主線未前進時的案件改版與人工接手

基線 `9cdd0e75c1bf9eb59bc786534f1c0deea4b5ff59`，程式與測試
`13010e5a5ec30614b895fd14c353040fd71d4dd4`。同一主線與有效 grant 下，
read_agent_events、read_booking_receipts 原先未自行比對案件與 Work，也未核對回覆租約。
services/conversations/context.py 的 _authorize_read 現透過 locked_lease 取得主線鎖，
以 db/repository/execution_repository.py 的 assert_agent_revisions 核對同租戶案件、
需求、owner、Work 版本及歸屬，再驗 grant 與 check_ai_reply。這只保護 Agent 讀取，
執行權、批准及交易期限仍須在派送時檢查。

- 沿用「檢查環境與界線」環境及命令。基線加入新案例後執行
  `python -m pytest -q tests/full_v1/execution/test_travel_tools.py -k changed_case --tb=short`，
  6 失敗、1 通過、26 未選取，exit 1。修正後移除篩選並加 `--disable-warnings`，
  33 通過，exit 0。模擬資料庫讀值與有效 grant，驗證兩入口拒絕過期版本、舊 epoch
  與缺少 Work，並保留有效讀取。test_agent_replay.py 增加正式 PG 對照，未實跑。
- 六目錄與 ownership、knowledge 816 通過，exit 0。DB 三目錄 207 略過，exit 0，
  缺 ENG02_ADMIN_DATABASE_URL／DATABASE_URL。隔離匯入 #316
  `8a920bfe2a3c1fe66858f276f51e412686834bfb` 兩檔合跑 test_agent_orchestration.py
  與 test_travel_tools.py，67 通過，exit 0。validate_repository、check_secret_hygiene、
  eng09_preflight、full_v1_inventory、inventory unittest、兩項 Node 及 diff --check 均 exit 0。
- 全倉非 DB 加 `--tb=short`，3570 通過、24 失敗，exit 1。隔離 dev
  `13ddc093a2ac2abb2fcf60b935d97b6ca831f53b` 的 gateway_contract 32 通過、24 失敗，
  exit 1。排序 FAILED 清單 diff exit 0，兩者均見 RECEIPT_MISSING。
  #316 仍 OPEN，FV1-EXECUTION-TOOLS-DEV-3 已 blocked。待 Supervisor 協調 Gateway
  及售後共用契約寫入者，operation_once、durable_gap 仍缺整合驗證。本版未確認 hosted，
  未驗真實 SDK、供應商、瀏覽器、部署或外部驗收。

### trusted_execution｜查價期限與共用工具擴充

- 基線 `0f40acd3349294484e9a3397e382a853853d8db6` 加入
  `tests/full_v1/execution/test_travel_tools.py` 的期限回歸後，以「檢查環境與界線」
  的 Python 執行 `python -m pytest -q tests/full_v1/execution/test_travel_tools.py -k quote_deadline --tb=short`，
  4 失敗，exit 1。決策期限已到仍查價，庫存或價格到期仍查場次，查完場次後價格到期仍查設備。
  `89162d2ef71967f89f124750aa2c69a189f79b60` 的 ReadTools 在各次讀取前核對決策與庫存期限，
  QuoteCatalog.refresh 在每次庫存查詢前核對價格期限。模擬時鐘與供應商，核對實際呼叫次數。
  同命令移除篩選並加 `--disable-warnings`，37 通過，exit 0。
- 共用契約已有寫入者 Codex2。隔離匯出上述修正版，覆入 #316
  `8a920bfe2a3c1fe66858f276f51e412686834bfb` 的 agent.py、test_agent_orchestration.py
  及 #321 `7cfae1a2f8619d4c47ffcff39b7f85eda2ea5818` 的 thread-scope.schema.json、
  thread_scope.py、test_thread_scope.py。加入本輪案例後以同工具測試命令改用
  `-k 'gateway_uses or schema_extension'`，4 失敗，exit 1。gateway_tools 查無改期說明，
  ResponsesModel 仍放行三種尚無派送路由的提案。#316 run_turn 對其餘工具會進入訂位分支。
- 修正 `1975cb4128dcbd3d9017b006d97432d4249985cc` 讓 SDK 結果、模型 schema 與 Gateway
  共用已接通的工具清單。隔離重跑 4 通過，exit 0。隔離執行
  `python -m pytest -q --disable-warnings tests/full_v1/{booking/test_agent_orchestration,execution/test_travel_tools,contracts/test_thread_scope}.py --tb=short`
  82 通過，exit 0。這項保護限於 ResponsesModel，待 #316、#321 合入才可在唯一 run_turn
  逐動作分派、重驗授權與回寫收據。尚未對模型開放改期、取消及退款。
- 以修正 SHA 沿用「檢查環境與界線」命令。六目錄加 ownership、knowledge 823 通過，
  exit 0。DB 三目錄缺 ENG02_ADMIN_DATABASE_URL／DATABASE_URL，207 略過，exit 0。
  全倉非 DB 加 `--tb=short`，3577 通過、24 失敗，exit 1。隔離 dev
  `13ddc093a2ac2abb2fcf60b935d97b6ca831f53b` 的 gateway_contract 32 通過、24 失敗，
  exit 1。排序 FAILED 清單 diff exit 0，兩邊均見 RECEIPT_MISSING。
  validate_repository、check_secret_hygiene、eng09_preflight、full_v1_inventory、
  inventory unittest、兩項 Node 及 diff --check 均 exit 0。
- #316、#321 的 validate 仍失敗，#327 `a96ee111eeaa1ef242065bc80d36c90f0a7ce25f`
  的變更清單未包含 connectors/voice_gateway/boundary.py。待 Supervisor 協調該檔修復。
  context_policy、operation_once、durable_gap 的跨領域整合仍待驗。本輪未確認 hosted、
  瀏覽器、真實 SDK、供應商、金流或部署，正式整合交 VOICE-E2E-TRAVEL-01。

### 2026-12-21｜UCV-05 單一 Agent 派送、受理與重啟

本節接續前述四項驗收。合入 dev `ddda20e2b1db0f6289d568dae004f8f48100ed64` 後，
共用契約已提供售後工具與收據。先前 #316、#321 和 Gateway 阻塞紀錄保留供追溯。
以下是開發證據，候選與合併後驗收另由 PR 和同版工作流記錄。

| 驗收項 | 觸發、修正與證據 | 驗證界線 |
| --- | --- | --- |
| context_policy | `services/conversations/context.py` 的 read_agent_events、read_tool_receipts 依原事件與 outbox 重建。test_agent_replay.py 換連線及渠道重讀，保留原案授權，拒絕過期版本、撤權與缺失配對。test_agent_context.py 排除備註及其他案件。 | PG 用合成主線。模型用注入的 Responses client 測試替身。 |
| trusted_execution | `5fa33d6b9ba56f416586032d63b8a16de2239080` 的 run_turn 對三種售後提案誤走訂位。依前輪重現，test_aftercare_never_consumes_booking_authority 三例失敗。`714d48c9d0c8b531bd5bc822ae5e75eacece29a3` 起按目的分派，`da4922c73a77eb56f66dfeaf5fc791e0d2e6ac18` 接 AgentAftercare，`50523eb186c2084944e87051fd42839935ed6c71` 對齊模型及 Gateway。test_submit_denied_before_provider 核對撤權、版本與資源不符時無 action、零外送。 | 渠道權限、當前試算與領域來源由服務端注入。實際帳號、權限和營運可用性未驗。 |
| operation_once | test_thread_tools_pg.py 用正式 Aftercare、兩條連線及供應商替身驗證改期、取消、退款。競爭只送一次，重連後 PENDING 等待，UNKNOWN 以原鍵查核，退款核對原付款保留與已退金額。訂位透過 _Dispatch 在 TX1 寫 ACCEPTED，以 task 作收據、attempt 作證據，TX2 另記觀察。 | 受理僅證明本地工作已派送至執行流程。外部完成、查證與通知各有獨立證據，收到聯絡不等於接受。 |
| durable_gap | test_execution_worker_and_lifecycle.py 驗等待、排程、失效與重啟，test_conversation_ownership.py 驗人工接手。補齊訂位中斷、背景查核與 webhook 未回寫的缺口，使用原租約、fence、Thread 與 outbox。 | 現有執行器可復原這些情境，未發現需要第二執行器或 Temporal 遷移的缺口。未增加 OSS 元件。 |

- `e5415ef66c2a70e3c25a2ff1e5b39a74d9e36566` 的 [hosted 50758481217](https://github.com/ajoe734/travel-ai-platform/actions/runs/50758481217)
  在 Ubuntu 24.04、PostgreSQL 16 執行 repository-validation.yml 三個 job 皆成功。
  非 DB 3776、DB 1093 通過，含售後外部成功後 TX2 回滾、重新連線與雙連線競爭。此版尚無後續訂位修正。
- 以「檢查環境與界線」的 Python 執行
  `python -m pytest -q tests/full_v1/booking/test_agent_orchestration.py --tb=short --disable-warnings`。
  `4c1ad725d2d5ca9747078779d0794ec61c4a392c` 加 `-k booking_crash`，派送中斷後無收據，1 失敗，exit 1。
  `9581e7912a6cf71463cf161ff8b60c2cf1b7adb5` 整檔 38 通過，exit 0。切換渠道重提只返回受理，補查呼叫原鍵一次。
- `bdc5541b6d7994dd3504c5eca7e295f3822b312b` 加 `-k background_booking`，背景查核未產生新觀察，1 失敗，exit 1。
  `e20bfdd494ff9ca57ef1bee02cf98f62ac5e71dd` 由 FulfillmentService._project_booking_check 回寫，
  以同參數改跑 tests/full_v1/booking，252 通過，exit 0。
  `d92d2f4afe8dfd21d8b5568a4e3fdb47c20a7a5a` 加 `-k pending_booking_webhook`，2 通過，exit 0。
  模擬儲存與供應商邊界，正式 worker、原鍵、主線驗證及模型工具路由均參與，驗證接受與拒絕後跨渠道讀回不再外呼。
- Linux、Python 3.12.3、pytest 8.3.4、Node 24.22.3。沿用「檢查環境與界線」命令，
  e20bfdd 全倉非 DB 加 `--tb=short` 3778 通過，d92d2f4 六目錄加 ownership、knowledge
  875 通過，皆 exit 0。d92d2f4 本機 DB 三目錄缺連線，222 略過，exit 0。
  訂位 Agent 的中斷與 webhook 組合在本機使用儲存替身，與正式 PG 的 worker、重建及售後案例分列。
  VM 未啟動服務。未跑瀏覽器、真實 SDK、電話、供應商、金流或部署，正式整合交 VOICE-E2E-TRAVEL-01。

### PR #361 退修補驗（人工接手後交還 AI）

Antigravity 審查 `2d4012f1e300dba0659569d8da8d974b6688c560`。原送出時的
`operation.ownership` 保留為歷史證據，交還 AI 後執行權版本已遞增。
`AgentAftercare._check_lookup` 若要求兩版相等，重新取得權限者無法補查。
同步 dev `1d31f8a9eddb4cf58878eb46a07a36ed0f98200a` 後，
`f9d4482d0ed34a833bdae0dc4458cd95188898fa` 保留舊產品碼並加入 PG 重現，
[push](https://github.com/ajoe734/travel-ai-platform/actions/runs/50762902664)
與 [PR](https://github.com/ajoe734/travel-ai-platform/actions/runs/50762912531) 僅供定位。
修正 commit 為 `5fcb49ab3d4d7da23432e4c9790068445438acc9`。

| 驗收項 | 正式路徑與回歸 |
| --- | --- |
| context_policy | `run_turn` 經 `_snapshot`、`read_tool_receipts` 由語音讀回 LINE 原案，最終收據仍綁原提案與原版本。 |
| trusted_execution | `_check_lookup` 移除對歷史執行權的相等要求。保留渠道、資源、`remedy_guard` 版本與交易核對、`check_ai_submission` 當前雙重歸屬。舊執行權拒絕。 |
| operation_once | `test_agent_aftercare_restart[HANDOFF-…]` 涵蓋取消、改期、退款。逾時後人工持有時零補查，交還後同鍵一次 submit、一次 lookup，核對唯一 remedy_action、SUCCEEDED 收據與退款保留額。 |
| durable_gap | 使用既有 `apply_thread_event`、`take_over_work`、`return_work_to_ai` 與重連，驗證 owner_epoch 1 → 5、owner_revision 0 → 2。無新增執行器或依賴。 |

Linux、Python 3.12.3、pytest 8.3.4。本機以
`python -m pytest tests/full_v1/aftercare/test_thread_tools.py -q -k lookup --tb=short`
對修正前產品碼注入合成租約、時鐘及授權來源，正式查核在 UNKNOWN、SUBMITTED
均拋 PermissionError（2 失敗，exit 1）。修正後整檔 5 通過（exit 0）。
`python -m pytest -q --disable-warnings tests/db/full_v1_{booking,execution,aftercare}`
缺本機 PG 連線，225 略過（exit 0）。正式 schema 由 hosted
`pytest tests/db -v` 驗證。最終候選完整 SHA、同版 CI、各項命令及結果記於
[PR #361](https://github.com/ajoe734/travel-ai-platform/pull/361)。
僅合成渠道證據與模擬外部來源，未跑真實供應商、電話、模型、金流、瀏覽器或部署。

### ReadTools 的知識判定（VOICE-E2E-TRAVEL-01-DEV-42）

`ReadTools` 把同一個 `deadline` 交給檢索與 `judge_evidence`。兩者送出前都重驗渠道、grant 與來源快照，
因此檢索期間撤權時，旅客問題與片段不會送往判定模型。判定期間不持有資料庫交易。

檢索回應抵達時截止點已過，仍重讀來源並完成核對，但不再送出判定，結果為 UNKNOWN。
此前這種情況會回 FOUND，現在沒有經過判定，不能視為有答案。

判定契約、限制與測試見[知識工具契約](../source_context/knowledge.md#結果及引用)。
真實模型與判定品質未驗，原卡為 VOICE-E2E-TRAVEL-01。
