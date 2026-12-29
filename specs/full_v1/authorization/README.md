# FV1-AUTH 執行授權與驗收紀錄

基線為 `06d487cb9944cb23a52bc35e0ec949a3c37529d0`。本版補充 [ENG-03 命令](../../authorization/api-contract.md) 與 [授權設計](../../../docs/sd/authorization-and-approval.md)，沿用 migration 0002、0003、0005 及 ADR 0003。沒有新增公開路由、套件或資料表。

## 呼叫與信任邊界

以 `AuthorizationService(PostgresAuthorizationRepository(conn, tenant_id=tenant, authority=source))` 建立服務。連線取自 `db.repository.db.connect`，租戶來自已驗證的工作階段。每個命令開啟 tenant transaction，使用租戶交易鎖排序授權命令及撤回。這項設計會序列化同租戶的授權寫入。簽發、消耗及送出檢查使用取得鎖後的資料庫時間。呼叫端可把消耗、金額保留與 outbox 放在同一外層交易，外部 I/O 在提交後執行。lease、金流保留、結果查核及通知仍歸原 worker 負責。

`services/authorization/policy.py::Authority` 是必填的受信任服務端介面。實作者要在交易內讀取已驗證的本地資料，缺資料即拒絕。不可用工具參數、來源文字或 OAuth 狀態填入這些結果。

- `permits` 依租戶、賦權者或 Work principal、動作、身分證據及指定資源查當期權限。批准後仍查 `retain_approval` 與 `execute`。
- `current` 依 Work 與 root business key 取得完整當期商業內容。須含 ENG-03 展示欄位、同租戶的 work_id 與 target_id 參照、work_revision、owner_revision、root_business_key 和 approval_option_id。manifest_items 按 item_id 排序且不重複，逐項列 operation、resource_ref、resource_revision、purpose、expires_at 及適用的 channel、account、amount。退款須列原路帳號與幣別精度，實際可退餘額另由金流層原子保留。
- `record_customer_consent` 只接收 evidence_ref，由 `confirmation` 取回 CustomerConsent 欄位及明確的 EXPLICIT_ACCEPT。文字用 TEXT_CONFIRMATION，口語用 VOICE_CONFIRMATION 加 readback_hash 和受控 utterance_ref。target_hash 涵蓋除尚待產生的 required_consent_refs 外所有交易內容。確認後填入同租戶 consent refs，對應 subject、Case、需求、報價、用途與期限。退款、訂位、改期及來源要求 customer_consent_required 的操作都需要同意。每次執行重新查證，改口後來源須撤銷舊證據。

## 商家政策與執行

商家由 EMPLOYEE 確認完整決策展示版。一次性批准僅適用相同內容及根操作。持續政策以 `AUTHORITY_GRANT` 決策的不可變 ApprovalRecord 作版本，grant_refs 指向該紀錄。單一政策項目指定允許的主體種類 principal_kind、操作、用途、目標類型、渠道、帳號、金額上限及政策版。預設限同資源與版本，明列 resource_scope 為 TENANT_TARGET_TYPE 才跨同租戶同類目標。max_uses 是該版可簽發的根操作數，與退款金額預算分開。多項同操作同版有效政策有歧義時停止自動簽發。政策與逐筆批准不能互換。

`try_issue_policy_covered_authorization` 自動找政策，與直接指定依據同走 `issue_execution_authorization`。每個 Work/root 的簽發摘要、nonce 摘要、批准驗證與送出紀錄保存在 idempotency_key_record 的 authorization.* 命名空間。未由可信命令確認的舊紀錄不能轉用為 FV1 依據。原有 fulfillment 與 publication 業務入口仍共用 approval_repository 的讀取及有效性投影，未變更其外部契約。測試直接匯入 tests/full_v1/authorization/memory.py，正式儲存不載入測試套件。

根 ExecutionTask 的 request_snapshot 為完整當期內容，request_hash 用 travel-approval-v1 計算。消耗時鎖定 task，寫入唯一 AuthorizationUse 並回填 task。GROUP 不直接送出，precheck_before_dispatch 和 mark_dispatched 須傳 child_task_id。子 task 的快照為單一完整 manifest item，逐項綁定同一 use。撤回後拒絕新執行，已送出的紀錄留給查核。

## 驗收與修正紀錄

實作與測試版 `75b09186aad8e10e9df958b7a0e92290a7821d0b`。[Hosted run 49793374651](https://github.com/ajoe734/travel-ai-platform/actions/runs/49793374651) 的 validate、db-migration-lifecycle、db-repository-tests 均成功。下表 PG 案例均在 `tests/db/full_v1_authorization/test_authorization.py`。最後文件提交的候選 SHA 與 CI 由 PR 及原任務 handoff 記錄。

| 驗收項 | 原始碼與修正 | 舊版與修正版結果 | 命令及證據 | 未驗範圍 |
|---|---|---|---|---|
| V1-AT-013、043、046 批准範圍、時效及撤權 | service.py 的 _validate_scope_manifest_matches_payload、repository.py 的 _basis、_current、_task、_child | 基線對物件清單拋 TypeError，3 例失敗。d844d8f 起 3 例通過。PG 另拒絕錯租戶、過期、換資源、撤權、改版本及重綁子項 | python -m pytest tests/full_v1/authorization，修正後退出 0。PG 的 test_approval_time_window、test_group_requires_covered_child、test_competing_use_and_revocation 均通過 | 身分服務以 Sources 替代 |
| 兩執行者競爭及重啟查核 | approval_repository.lock_authority、repository.py 的 put_authorization_use_if_absent | 原版僅程序內鎖。兩條獨立 app_role 連線取得同一 use，關閉後第三條新連線查回相同紀錄及 task 指標 | hosted pytest tests/db -v 退出 0，test_competing_use_and_revocation 兩種依據均通過 | 驗證跨連線持久性，未重啟 PG 主機 |
| V1-AT-025、026、050、058 政策與旅客接受 | policy.py 的 covers、validate_evidence，repository.py 的 _consent、validate_issue | 原版僅查 capability。標準退款兩個 Work 各取得授權，第三案停下。超額、矛盾、改口、改價、冒用、沉默、OAuth 和模型聲稱被拒 | test_policy.py 及 hosted 的 test_policy_reusable_for_two_works_only、test_consent_and_policy_limits、test_reject_stale_and_replayed_evidence、test_conflicting_grants_and_explicit_grant_do_not_bypass_policy 通過，退出 0 | 文字及語音原件由受信任來源替身提供，未接電信或金流 |
| 既有入口與回歸 | db/repository/approval_repository.py 的 approval_is_effective | [a314a93](https://github.com/ajoe734/travel-ai-platform/actions/runs/49792651514) 刊登流程沿用較早查詢時間，2 例失敗。限定有展示內容的決策查生效起點後 [d2dc1a5](https://github.com/ajoe734/travel-ai-platform/actions/runs/49792935073) 通過。無展示內容的舊刊登維持原截止及撤回判定 | 本機 python -m pytest tests --ignore=tests/db -q 共 206 通過，python3 scripts/validate_repository.py 與 python3 scripts/check_secret_hygiene.py 均退出 0。VM 無資料庫，初次 PG 3 skip。最終 hosted PG 79 通過，其中本任務 8 項 | 待 Antigravity 獨審。未部署或呼叫真實供應商 |

## 持續授權規則生命週期（FV1-UI-MERCHANT-DEV-2）

基線為 `15a63fa28f13e6a966e294040fa0374c40989754`（`origin/dev`），母卡為 `FV1-UI-MERCHANT`。本版只補齊領域層 `services/authorization/` 與對應測試，不新增資料表或 migration，不修改 `clients/full_v1/`、`services/application/` 或 `services/onboarding/`。

### 儲存與權限設計

- **無新資料表／無 migration**：暫停與恢復控制紀錄採 append-only 方式保存於既有 `idempotency_key_record`（`operation = 'authorization.standing_rule_control'`，`actor_id = approval_id` UUID，`idempotency_key = str(sequence)`，`request_hash = payload_hash(record)`，`response_snapshot = Jsonb(record)`），直接沿用既有 RLS、`forbid_update_delete()` 不可變觸發器及主鍵唯一約束。查詢以數值序號排序（`CASE WHEN idempotency_key ~ '^[0-9]+$' THEN idempotency_key::integer END ASC`）。`approval_record` 永不修改。
- **統一權限與伺服器時鐘**：`PostgresAuthorizationRepository.command()` 以 `_AUTHORITY_REQUIRED_COMMANDS` 統一對 `approve_decision`、`reject_decision`、`revoke_approval`、`pause_standing_rule`、`resume_standing_rule`、`list_standing_rules`、`get_standing_rule`、`preview_standing_rule_impact` 執行 `Authority.permits(...)` 檢查，欠缺合法操作者結構或無權均拋 `ACTOR_ROLE_MISMATCH`；對 `_SERVER_NOW_COMMANDS` 一律以資料庫 `clock_timestamp()` 覆寫 `now`，防止呼叫端偽造時間。
- **狀態優先序與統一派送保護**：`services/authorization/policy.py::standing_rule_status` 依 `REVOKED > EXPIRED > PAUSED > ACTIVE` 判定狀態；`evaluate_standing_rule_effective` 另核對生效起點與原批准人 `retain_approval`。`issue_execution_authorization`、`try_issue_policy_covered_authorization`、`consume_authorization_use`、`precheck_before_dispatch`、`mark_dispatched` 共用 `_require_approval_effective` 與 `_require_grant_effective`；暫停、撤回或到期後新動作全部拒絕（`AUTHORIZATION_REVOKED`／`AUTHORIZATION_STALE`），已送出動作依 `revoke_approval` 既有分類標記 `DISPATCHED_PROCEEDS_TO_RECONCILIATION` 並保留 `root_business_key` 供查核。

### 公開方法與錯誤語意

所有方法位於 `services/authorization/service.py::AuthorizationService`：

| 方法 | 用途與回傳重點 | 主要錯誤 |
|---|---|---|
| `list_standing_rules(*, tenant_id, actor, now=None, verified_actor_ref=None, status=None, operation=None)` | 列出租戶內所有 `AUTHORITY_GRANT` 規則（可依狀態／操作篩選），每筆含對象、操作、用途、金額與次數上限、`used_count`／`remaining_uses`、效期、政策版本、批准人、狀態、`revocation`（已生效）、`scheduled_revocation`（未來 `effective_at` 已落盤的排程撤回）、`control_sequence`、`control_history`、`referenced_cases` | `CROSS_TENANT_REFERENCE_REJECTED`、`ACTOR_ROLE_MISMATCH`、`ValueError`（非法 status） |
| `get_standing_rule(*, tenant_id, approval_id, actor, now=None, verified_actor_ref=None)` | 讀取單筆規則完整投影（含已暫停／已撤回／已到期紀錄及 `scheduled_revocation`） | `CROSS_TENANT_REFERENCE_REJECTED`、`ACTOR_ROLE_MISMATCH` |
| `preview_standing_rule_impact(*, tenant_id, action, actor, now=None, approval_id=None, candidate_payload=None, expected_policy_version=None, verified_actor_ref=None)` | 支援 `CREATE`／`PAUSE`／`RESUME`／`REVOKE`，**不寫入任何狀態**（`persisted: False`）。`CREATE` 共用 `policy.validate_display`、`DecisionRequest` schema 與 `ManifestItem` schema 驗證。回傳 `can_apply`、`blockers`（含 `REVOCATION_ALREADY_SCHEDULED`）、`scheduled_revocation`、`overlapping_rules`、`conflicting_rules`、`not_yet_dispatched_authorizations`、`dispatched_authorizations` 與 `auto_coverage`（狀態含 `NO_ACTIVE_RULE`／`SINGLE_EFFECTIVE_RULE`／`SINGLE_RULE_EXHAUSTED`／`BLOCKED_BY_AMBIGUITY`，另附 `before/after_can_issue_new_actions`、`before/after_existing_authorizations_can_continue` 與一致的 `candidate_becomes_effective`） | `CROSS_TENANT_REFERENCE_REJECTED`、`AUTHORIZATION_SCOPE_MISMATCH`、`ACTOR_ROLE_MISMATCH`、`ContractShapeError`、`ValueError` |
| `pause_standing_rule(*, tenant_id, approval_id, paused_by, reason, expected_sequence, idempotency_key, now=None, verified_actor_ref=None)` | 附加 `PAUSE` 控制紀錄（不改寫 `approval_record`），回傳 `control`、`status: "PAUSED"`、`resent`、`affected_authorizations`（`NOT_YET_DISPATCHED_BLOCKED` 或 `DISPATCHED_PROCEEDS_TO_RECONCILIATION`）；同鍵同內容重送回 `resent: True` | `CROSS_TENANT_REFERENCE_REJECTED`、`ACTOR_ROLE_MISMATCH`、`VERSION_CONFLICT`、`IDEMPOTENCY_CONFLICT`、`AUTHORIZATION_REVOKED`、`AUTHORIZATION_STALE`、`ValueError` |
| `resume_standing_rule(*, tenant_id, approval_id, resumed_by, reason, expected_sequence, expected_policy_version, idempotency_key, now=None, verified_actor_ref=None)` | 重新核對操作者權限（限 `EMPLOYEE`）、原批准人 `retain_approval`、撤回狀態、效期、`expected_policy_version`、`expected_sequence` 後附加 `RESUME` 控制紀錄；保留原已使用次數不重設 | 同上（另含原批准人失權 `ACTOR_ROLE_MISMATCH`、版本不符或到期 `AUTHORIZATION_STALE`） |

#### 影響預覽的授權結果分類

- **未送出（`not_yet_dispatched_authorizations`）**：`NOT_YET_DISPATCHED_BLOCKED`、`NOT_YET_DISPATCHED_BLOCKED_BY_CONFLICT`、`NOT_YET_DISPATCHED_UNBLOCKED`（暫停／撤回衝突規則後，同組既有授權解除阻擋，包含只剩已用罄規則但既有授權仍可續用的情形）、`ELIGIBLE_ON_RESUME`、`REMAINS_BLOCKED_BY_CONFLICT`、`REMAINS_BLOCKED`、`SCHEDULED_REVOCATION_PENDING`（已有未來排程撤回）、`AUTHORIZATION_EXPIRED`（未送出授權本身 `expiry <= now`，在 `PAUSE`／`REVOKE`／`RESUME`／`CREATE` 四種預覽一致判定，與 `_check_authorization_still_valid` 的 `AUTHORIZATION_STALE` 對齊）。
- **已送出（`dispatched_authorizations`）**：一律維持 `DISPATCHED_PROCEEDS_TO_RECONCILIATION`（包含 `RESUME` 預覽），不誤導重送。
- **規則用罄與衝突一致語意**：用罄規則（`remaining_uses == 0`）仍計入歧義；若暫停／撤回他規後只剩該筆用罄規則，`auto_coverage.after_status` 回 `SINGLE_RULE_EXHAUSTED`（`after_effective_rule_id: None`、`after_can_issue_new_actions: False`、`after_existing_authorizations_can_continue: True`）。`CREATE` 在 `BLOCKED_BY_AMBIGUITY` 時 `candidate_becomes_effective` 為 `False`。`REVOKE` 若已有未來排程撤回，預覽回 `can_apply: False`、`blockers: ["REVOCATION_ALREADY_SCHEDULED"]`、`after_status == before_status`；因 `put_revocation_if_absent`採 first-wins，重送立即撤回仍回 `resent: True` 而不會提前生效。

### 已知範圍外限制：`services/execution/` 排程閘道（首輪退修第 6 項）

- **現況與位置**：`services/execution/engine.py:1406` 直接呼叫 `db.repository.approval_repository.approval_is_effective(...)`，未檢查 `authorization.standing_rule_control` 的暫停紀錄；對已暫停的持續規則該閘道回 `(True, True)`，而 `PostgresAuthorizationRepository.is_approval_effective` 回 `False`。
- **外部副作用保護**：worker 後續在 `mark_dispatched` 仍會經 `AuthorizationService` 拋出 `AUTHORIZATION_REVOKED`，因此**不會外送**（fail closed）。
- **批次風險**：`services/execution/worker.py:2117` 的 `run_due_schedules`（`raise_on_auth_error=False`）未攔截 `mark_dispatched` 拋出的 `AUTHORIZATION_REVOKED`，導致單筆暫停規則會中止整批後續到期項目（撤回則會回 `BLOCK` 並續跑）。目前 `services/` 內尚無 `run_due_schedules` 的正式呼叫端。
- **未修改原因與接手卡**：`services/execution/` 與 `db/repository/` 不在 `FV1-UI-MERCHANT-DEV-2` 的 `write_scopes` 內（本輪未擴 scope）。在正式接線 `run_due_schedules` 前，請由 Supervisor 協調執行層後續卡／母卡 `FV1-UI-MERCHANT` 整合時讓 `services/execution/engine.py:1406`（或 `approval_is_effective`）共用暫停判斷，並補「暫停一筆、其他到期項照跑」回歸案例。

### Convergence 差異同步與保留原作者

比對 `.artifacts/task-drafts/convergence`（`80612611..d2a406af`）：

- **已採納（提交 `711ea7bb`，保留原作者 `ajoe734 <169176954+ajoe734@users.noreply.github.com>`、`Original-LLM-Agent: Codex`）**：`eab0168b`、`7d0883c0`、`87bdaaf8` 之領域層差異——`Authority` 預設 fail-closed、`PostgresAuthorizationRepository` 選填 `nonce_actor_id`、`REJECTED` 必須帶選項、`_current` 對 `None` 拋 `AUTHORIZATION_STALE`、`memory.py::issue_nonce` 選填 `actor_id`、`test_policy.py::test_confirmation_only_cannot_approve_or_dispatch`。
- **未採納（DEV-2 歷史決策）**：`34f1a2bb` 移除 `repository.py::__getattr__`（當時 `tests/authorization_service_test.py` 與 `tests/eng09_fault_drill_test.py` 不在 DEV-2 `write_scopes`，仍透過該入口匯入 `InMemoryAuthorizationRepository`；**後續已由 `FV1-UI-MERCHANT-DEV-4` 完成遷移、刪除代理與移除盤點例外，詳見文末章節**）；`a004a275`／`bde3f3d6` 的 `services/application/rules.py`（應用層不在授權領域卡範圍）。

### `services/onboarding/service.py` 核對紀錄（交回母卡）

- `services/onboarding/service.py:382` 的 `_grant()` 透過 `PostgresAuthorizationRepository.get_grant(ctx.tenant, str(key))`（向後相容 `now=None` 預設取資料庫 `clock_timestamp()`）讀取持續規則。
- 因為 `get_grant()` 與 `_basis()` 現在都會排除暫停中規則，暫停規則在導入就緒度判定中會自動 fail closed（不會被視為有效政策或誤判為 `READY`）；且當兩條規則衝突時暫停其中一筆，另一筆會自然成為唯一候選。
- **後續協調項**：`onboarding` 目前未區分「尚未核准任何規則」與「規則已被暫停」，若母卡 `FV1-UI-MERCHANT` 的 UI-20／導入畫面需要顯示「規則暫停中」提示，請由母卡另行協調修改 `services/onboarding/service.py`。

### 交回母卡 `FV1-UI-MERCHANT` 的 `rules` 操作對應

UI-20、正式 HTTP、瀏覽器與實機驗收仍由母卡 `FV1-UI-MERCHANT` 完成；建議接線對應如下：

- `list`／讀取：`AuthorizationService.list_standing_rules`、`AuthorizationService.get_standing_rule`
- `preview`：`AuthorizationService.preview_standing_rule_impact`（`CREATE`／`PAUSE`／`RESUME`／`REVOKE`）
- `save`：沿用既有 `create_decision`／`propose_revision`／`approve_decision`（`decision_type="AUTHORITY_GRANT"`）
- `pause`：`AuthorizationService.pause_standing_rule`（需 `expected_sequence` 與 `idempotency_key`）
- `resume`：`AuthorizationService.resume_standing_rule`（需 `expected_sequence`、`expected_policy_version` 與 `idempotency_key`）
- `withdraw`：沿用既有 `revoke_approval`

### 驗證紀錄（§0.7）

首輪審查退修基線為 `1fe35365c9914f5b2a0835f0686fbca3d04fd791`（PR #571）；下列第 1–5、7 項已完成修復與本機驗證，第 6 項為範圍外限制已揭露並交接。

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
|---|---|---|---|---|
| F1（驗收 3）暫停／撤回預覽漏列同組受影響未送出授權 | `service.py::preview_standing_rule_impact`（PAUSE／REVOKE 分支） | `1fe35365` probe：PAUSE 規則 2 回 `not_yet_dispatched=[]`；修正後 PAUSE／REVOKE 皆列規則 1 的 X 為 `NOT_YET_DISPATCHED_UNBLOCKED`（3 規則衝突時為 `REMAINS_BLOCKED_BY_CONFLICT`） | `test_preview_pause_and_revoke_list_unblocked_peer_authorizations`、PG `test_exhausted_rule_peer_unblock_conflict_dispatch_block_and_scheduled_revocation`（本機單元 115 passed，exit 0） | PG 實跑待本候選 hosted `db-repository-tests` |
| F2（驗收 3）用罄規則誤報生效、`candidate_becomes_effective` 不一致 | `service.py::_coverage_status`、`preview_standing_rule_impact` | `1fe35365` probe：用罄規則 1 仍回 `SINGLE_EFFECTIVE_RULE=規則1`（實測 `try_issue=None`）、CREATE 衝突時 `candidate_becomes_effective=True`；修正後回 `SINGLE_RULE_EXHAUSTED`（`after_effective_rule_id=None`、`after_can_issue_new_actions=False`、`after_existing_authorizations_can_continue=True`），CREATE 衝突為 `False` | `test_preview_exhausted_rule_and_create_candidate_effective_consistency`、PG `test_exhausted_rule_peer_unblock_conflict_dispatch_block_and_scheduled_revocation`（exit 0） | PG 實跑待本候選 hosted `db-repository-tests` |
| F3（驗收 3/4）RESUME 預覽將已送出授權標成 `ELIGIBLE_ON_RESUME` | `service.py::preview_standing_rule_impact`（RESUME 分支） | `1fe35365` probe：`dispatched_authorizations=['ELIGIBLE_ON_RESUME']`；修正後無論是否受阻均維持 `DISPATCHED_PROCEEDS_TO_RECONCILIATION` | `test_resume_preview_keeps_dispatched_for_reconciliation`、`test_preview_conflict_resolution_and_zero_writes`（exit 0） | PG 實跑待本候選 hosted `db-repository-tests` |
| F4（驗收 3/6）CREATE 預覽驗證寬於 `policy.validate_display` | `policy.py::validate_display`、`service.py::_validate_candidate_standing_rule_payload`、`memory.py::put_decision` | `1fe35365` probe：4 種錯誤內容預覽均 `can_apply=True`、`validate_display` 均 `AUTHORIZATION_SCOPE_MISMATCH`；修正後共用 `validate_display` 與 `ManifestItem` schema，全數拒絕 `AUTHORIZATION_SCOPE_MISMATCH` | `test_validate_display_rejects_mismatched_or_missing_fields`、`test_create_preview_shares_validate_display_rules`、PG `test_exhausted_rule_peer_unblock_conflict_dispatch_block_and_scheduled_revocation`（exit 0） | PG 實跑待本候選 hosted `db-repository-tests` |
| F5（`memory.py` 與 PG 一致）`recheck()` 為空 | `tests/full_v1/authorization/memory.py`（`validate_issue`、`recheck`）、`test_standing_rules.py`、`test_standing_rule_lifecycle.py` | `1fe35365` probe：衝突時 `find_covering_grant=None` 且無 `AuthorizationUse` 仍 `mark_dispatched` 成功；修正後無 use 拋 `AUTHORIZATION_SCOPE_MISMATCH`、衝突拋 `POLICY_APPROVAL_REQUIRED`，暫停衝突規則後放行 | `test_memory_recheck_enforces_use_and_blocks_conflict_until_paused`、`test_concurrency_pause_vs_dispatch_and_resume_once`、PG 同案例（exit 0） | PG 實跑待本候選 hosted `db-repository-tests` |
| F6（驗收 4 執行端）`engine.py:1406` 未看暫停、`run_due_schedules` 未接例外 | `services/execution/engine.py:1406`、`services/execution/worker.py:2117`（範圍外，未修改） | 本輪未改動執行層；已核對 `mark_dispatched` 仍會拋 `AUTHORIZATION_REVOKED` 防外送，但批次會中止 | 詳見上方「已知範圍外限制」；執行層既有回歸 765 passed（exit 0） | 需 Supervisor 協調擴 scope 或後續接線前處理卡補共用判斷與批次續跑測試 |
| F7（低）未來 `effective_at` 撤回未在讀取與預覽揭露 | `repository.py::get_standing_rule_record`、`service.py::_project_standing_rule`、`preview_standing_rule_impact`、`memory.py::get_standing_rule_record` | `1fe35365` probe：`status=ACTIVE`、`revocation=None`、無 `scheduled_revocation`、`REVOKE` 預覽 `can_apply=True`、重送立即撤回回 `resent=True`；修正後揭露 `scheduled_revocation`，`REVOKE` 預覽回 `can_apply=False`、`blockers=['REVOCATION_ALREADY_SCHEDULED']`、`after_status==before_status` | `test_scheduled_future_revocation_disclosed_in_read_and_preview`、PG 同案例（exit 0） | PG 實跑待本候選 hosted `db-repository-tests` |
| 既有回歸、DB 收集與靜態衛生 | 全部授權與相關模組 | 首輪 108 passed → 本輪 115 passed；execution／publication／improvement／onboarding 765 passed | `/tmp/fv1-ui-operations-venv/bin/python -m pytest tests/full_v1/authorization tests/authorization_service_test.py tests/eng09_fault_drill_test.py -v`（exit 0，115 passed）；`tests/full_v1/{execution,publication,improvement,onboarding}`（exit 0，765 passed）；`tests/db/full_v1_authorization/{test_authorization,test_standing_rule_lifecycle}.py --collect-only`（exit 0，16 collected）；`validate_repository.py`、`check_secret_hygiene.py`、`full_v1_inventory.py`、`unittest discover -s tests/full_v1/inventory -v`（12 ok）、`eng09_preflight.py --env-file .env.example --example`（全 exit 0） | 本機 VM 無 PostgreSQL（未執行 PG 實跑）；Hosted run `52085537312`（`1fe35365`）審查時尚在 queued，新候選推送後觸發新 run，狀態待追蹤 |

#### 第二輪審查退修紀錄（基線 `abfa4de302ccdc95d74afa402664df80e4e8640d`）

首輪 F1–F5、F7 經獨立審查確認已消除；F6 仍依範圍外限制維持交接。以下為第二輪新增的 3 項退修：

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
|---|---|---|---|---|
| R2-1（驗收 7）PG 生命週期測試共用 `trusted:1` 證據被第二次簽發覆寫 | `tests/db/full_v1_authorization/test_standing_rule_lifecycle.py`（`Sources`、`pg_env`、`_record_consent`、`_issue_for_new_work`） | `abfa4de3` 無 PG probe（配正式 `record_consent`／`_consent`／`validate_evidence`）：`before_second=OK, after_second_x=UNVERIFIED_APPROVAL_REJECTED, after_second_n=OK`；修正為每份 consent 使用獨立 `evidence_ref`（`trusted:1/2/3`）並保留對應證據快照後：`before_second=OK, after_second_x=OK, after_second_n=OK` | 未放寬正式 `_consent`、未刪除 `auth_x` 派送斷言；已審計同檔其他測試案例。`test_standing_rule_lifecycle.py` 收集正常 | 本機 VM 無 PostgreSQL，PG16 實跑待本候選 hosted `db-repository-tests` |
| R2-2（驗收 3）預覽把已過期的未送出授權誤標為可派送 | `services/authorization/service.py::preview_standing_rule_impact`（`_append_preview_auth`）、`test_standing_rules.py`、`test_standing_rule_lifecycle.py`、本 README | `abfa4de3` probe（`expiry=01:30`、`now=03:00`）：`pause_outcome=NOT_YET_DISPATCHED_UNBLOCKED`、`resume_outcome=ELIGIBLE_ON_RESUME`、`mark_dispatched=AUTHORIZATION_STALE`；修正後 `PAUSE`／`REVOKE`／`RESUME`／`CREATE` 四種預覽對 `expiry <= now` 的未送出授權一致回 `AUTHORIZATION_EXPIRED`（已送出維持 `DISPATCHED_PROCEEDS_TO_RECONCILIATION`） | `test_preview_marks_expired_undispatched_authorizations_consistently`、PG `test_preview_expired_undispatched_authorization_matches_dispatch_stale`（exit 0） | PG 實跑待本候選 hosted `db-repository-tests` |
| R2-3（低）CREATE 預覽對無效 `work_id`／`target_revision` 仍回 `can_apply=True` | `services/authorization/service.py::_validate_candidate_standing_rule_payload`、`test_standing_rules.py`、`test_standing_rule_lifecycle.py` | `abfa4de3` probe：`work_id="work-1"` 與 `target_revision=None` 皆回 `can_apply=True`；修正後先執行 `validate_display` 再對完整合成決策執行 `DecisionRequest` schema 驗證（不消耗 `self._new_id()`），兩者皆拋 `ContractShapeError` | `test_create_preview_validates_decision_request_schema` 與 PG 同案例斷言（exit 0） | PG 實跑待本候選 hosted `db-repository-tests` |
| 第二輪本機回歸、DB 收集與靜態衛生 | 全部授權與相關模組 | 授權等 115 → 117 passed；跨領域 765 passed；DB 收集 16 → 17 collected | `/tmp/fv1-ui-operations-venv/bin/python -m pytest tests/full_v1/authorization tests/authorization_service_test.py tests/eng09_fault_drill_test.py -v`（exit 0，117 passed）；`tests/full_v1/{execution,publication,improvement,onboarding}`（exit 0，765 passed）；`tests/db/full_v1_authorization/{test_authorization,test_standing_rule_lifecycle}.py --collect-only -q`（exit 0，17 collected）；`validate_repository.py`（12 originals, 1660 links, 5 JS）、`check_secret_hygiene.py`、`full_v1_inventory.py`、`unittest discover -s tests/full_v1/inventory -v`（12 ok）、`eng09_preflight.py --env-file .env.example --example`（全 exit 0） | 本機 VM 無 PostgreSQL；新候選推送後 hosted CI（含 `db-repository-tests`）由 PR #571 觸發，待確認結果 |

## 移除授權儲存測試替身代理與盤點例外（FV1-UI-MERCHANT-DEV-4）

基線為 `95578385d2717292bb06474a32034d6a0aaa9b77`（`origin/dev`），母卡為 `FV1-UI-MERCHANT`。本版只取回同庫 `codex/fv1-application-integrated-draft` 提交 `34f1a2bb59c7d7f59e66447eb99edee2ac3abbc3` 中授權儲存、兩支測試呼叫端、盤點與本規格之差異（對照 `a25891e289edee16e012a780d3fa9ffa9a137314`），並以獨立提交 `a9dc16722bfa04a5f6eda1948adb0997c3159f94` 保留原作者 `ajoe734 <169176954+ajoe734@users.noreply.github.com>`（`Original-LLM-Agent: Codex`），未整批套入舊草稿，亦未引入 `a25891e2` 的 `ENG-01A` `importlib` 盤點邏輯。

### 保留範圍與交回母卡／退役核對

- **保留既有正式實作**：完整保留 `#556`（合併 `7628e95c` 成員降級與原工作交接）、`#571`（合併 `47d5cabc` 持續授權查詢、影響預覽、暫停恢復及撤回）與 `#575`（合併 `c5cde669` 排程授權有效性及單筆拒絕隔離）在 `services/authorization/repository.py` 及其他模組的實作。
- **交回與去重**：本增量供商家母卡 `FV1-UI-MERCHANT` 與退役原卡 `FV1-RETIRE-DUPLICATES` 核對；合併後禁止重做此增量。未修改六組正式讀寫邊界、共用工作台／錄音權限（`FV1-UI-THREAD-CONTENT`）、旅客入口（`FV1-UI-TRAVELER`）、自動題庫（`FV1-ONBOARD-AUTO-QUESTION-BANK-20261226`）、外部渠道或真實交易。

### 刪改清單（6 檔）

1. `services/authorization/repository.py`：刪除第 43–51 行 `__getattr__` 測試替身代理（保留 `#571`、`#575` 所有正式實作）。
2. `tests/authorization_service_test.py`：第 24 行改為 `from tests.full_v1.authorization.memory import InMemoryAuthorizationRepository`；更新模組說明（指向 `tests/full_v1/authorization/memory.py` 與正式 `PostgresAuthorizationRepository`）；新增 `ProductionRepositoryIsolationTests`（同程序加掛 `tests/` 與 `-I` 隔離子程序雙情境）。
3. `tests/eng09_fault_drill_test.py`：第 10 行改為 `from tests.full_v1.authorization.memory import InMemoryAuthorizationRepository`。
4. `scripts/full_v1_inventory.py`：刪除 `full_v1.authorization.memory` 專用放行例外；保護 `ast.ImportFrom` 的 `node.module` 非空；新增規則拒絕非 `tests/` 模組直接匯入 `tests`／`tests.*`。
5. `tests/full_v1/inventory/test_inventory.py`：原 `test_legacy_test_double_is_scoped_to_its_importer` 更名並擴寫為 `test_no_implicit_test_directory_in_production_imports`，另新增 `test_production_cannot_import_tests_package_while_tests_can`，涵蓋正式模組暗中匯入 `full_v1.authorization.memory`（有無追蹤測試檔皆拒）、正式模組顯式匯入 `tests.full_v1.authorization.memory`（拒）、其他正式檔 `services/example.py` 匯入兩者（皆拒），以及合法測試檔 `tests/use_memory.py` 匯入 `tests.full_v1.authorization.memory`（通過）。
6. `specs/full_v1/authorization/README.md`：更新第 19 行現況說明、保留第 74 行 `FV1-UI-MERCHANT-DEV-2` 歷史未採納原因並註明已由本卡完成，新增本節刪改清單與 §0.7 證據表。

### 驗證紀錄（§0.7）

以下修前命令皆於基線 `95578385d2717292bb06474a32034d6a0aaa9b77` 實跑；修後命令皆於本卡工作樹完成修改後實跑（Python 3.12.3，pytest 8.3.4，venv `/tmp/fv1-ui-operations-venv/bin/python`）。

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
|---|---|---|---|---|
| 正式授權儲存模組移除 `__getattr__` 測試替身代理 | `services/authorization/repository.py`（刪除 `__getattr__`） | 修前（`95578385`）：`tests/` 在 `sys.path` 時印出 `True <class 'full_v1.authorization.memory.InMemoryAuthorizationRepository'>`（exit 0）；`-I` 隔離時 `has_getattr= True` 並拋 `ModuleNotFoundError`→`AttributeError`（exit 1）。修後：兩種情境皆 `has_getattr= False` 並直接拋 `AttributeError`（exit 1），不再載入替身 | 修前／修後對照 probe：`/tmp/fv1-ui-operations-venv/bin/python -c 'import sys; sys.path.insert(0, "tests"); import services.authorization.repository as r; ...'` 與 `-I` 變體；新增 `ProductionRepositoryIsolationTests` 2 例（納入 `pytest` 121 passed，exit 0） | 無 |
| 舊測試呼叫端統一直接匯入 `tests.full_v1.authorization.memory`、更新說明 | `tests/authorization_service_test.py`、`tests/eng09_fault_drill_test.py`、`specs/full_v1/authorization/README.md` | 修前：直接執行 `python -m unittest tests/authorization_service_test.py tests/eng09_fault_drill_test.py` 因依賴 `tests/` 在 `sys.path` 而失敗（`Ran 2 tests ... FAILED (errors=2)`，`ImportError`，exit 1）。修後：直接 `unittest` 通過（`Ran 75 tests in 0.814s OK`，exit 0）；全庫反查 `services/`、`db/`、`connectors/`、`scripts/` 無 `InMemoryAuthorizationRepository`／`full_v1.authorization.memory`／`tests.*` 匯入，`services/authorization/` 無 `__getattr__` | `git grep` 三項皆 0 matches；AST 全庫掃描非測試 `.py` 匯入 `tests`/`tests.*` 為 `AST_HITS= 0`（exit 0）；`unittest` 75 passed（exit 0） | `docs/` 與 `specs/` 歷史紀錄保留原脈絡 |
| 移除授權盤點例外並拒絕正式程式引用 `tests.*`／補齊正反例 | `scripts/full_v1_inventory.py`、`tests/full_v1/inventory/test_inventory.py` | 修前（`95578385`）：`external_imports` 對 `repository.py` 匯入 `full_v1.authorization.memory` 回 `[]`、匯入 `tests.full_v1.authorization.memory` 亦回 `[]`（僅 `services/other.py` 回 `['full_v1']`）。修後：兩者皆被拒（`['full_v1']`、`['tests']`），合法測試檔 `tests/authorization_service_test.py` 回 `[]` | `python3 scripts/full_v1_inventory.py`（exit 0）；`python3 -m unittest discover -s tests/full_v1/inventory -v`（12 → 13 tests OK，exit 0）；`/tmp/fv1-ui-operations-venv/bin/python -m pytest -q tests/full_v1/inventory/test_inventory.py`（13 passed，exit 0） | 靜態 AST 盤點不解析任意動態字串執行 |
| 保留現行 PG 授權、持續規則、排程拒絕隔離與撤回語意 | `services/authorization/repository.py`（保留 `#571`、`#575` 實作） | 修前基線 `pytest` 授權＋故障演練＋持續規則＋排程隔離 119 passed；修後新增 2 例隔離測試後 121 passed；`execution`／`onboarding`／`publication`／`improvement` 898 passed；`ci_select_tests` 6 passed | `/tmp/fv1-ui-operations-venv/bin/python -m pytest -q tests/authorization_service_test.py tests/eng09_fault_drill_test.py tests/full_v1/authorization tests/full_v1/execution/test_schedule_authorization_isolation.py`（121 passed，75 warnings，exit 0）；`tests/full_v1/{execution,onboarding,publication,improvement}`（898 passed，971 warnings，exit 0）；`tests/ci/test_ci_select_tests.py -k test_selection_on_the_current_repository`（6 passed，636 deselected，exit 0）；`tests/db/full_v1_authorization` 與 `tests/db/full_v1_execution/test_standing_rule_schedule.py` `--collect-only -q`（36 collected，exit 0） | **略過（VM 限制）**：本機 VM 無 PostgreSQL 執行檔／`DATABASE_URL` 且禁止啟動 Docker Compose，未執行 PG16 實跑；36 項 DB 回歸待核准後由同一候選 SHA 之 hosted CI `db-repository-tests` 實跑 |
| 靜態驗證、衛生檢查與單一候選 CI／獨審 | 全部 6 檔 | `validate_repository.py`（12 originals, 1687 links, 5 JS）、`check_secret_hygiene.py`、`eng09_preflight.py` 全數通過 | `python3 scripts/validate_repository.py`（exit 0）；`python3 scripts/check_secret_hygiene.py`（exit 0）；`python3 scripts/eng09_preflight.py --env-file .env.example --example`（exit 0） | 本候選 PR `validate-fast` 待推送後讀取；`ci-full` 與 `Claude` 異家獨審待 handoff 後對同一候選 SHA 執行 |
