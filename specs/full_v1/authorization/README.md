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

`try_issue_policy_covered_authorization` 自動找政策，與直接指定依據同走 `issue_execution_authorization`。每個 Work/root 的簽發摘要、nonce 摘要、批准驗證與送出紀錄保存在 idempotency_key_record 的 authorization.* 命名空間。未由可信命令確認的舊紀錄不能轉用為 FV1 依據。原有 fulfillment 與 publication 業務入口仍共用 approval_repository 的讀取及有效性投影，未變更其外部契約。舊測試透過延遲匯入使用 tests/full_v1/authorization/memory.py，正式儲存無記憶體預設值。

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
| `list_standing_rules(*, tenant_id, actor, now=None, verified_actor_ref=None, status=None, operation=None)` | 列出租戶內所有 `AUTHORITY_GRANT` 規則（可依狀態／操作篩選），每筆含對象、操作、用途、金額與次數上限、`used_count`／`remaining_uses`、效期、政策版本、批准人、狀態、`control_sequence`、`control_history`、`referenced_cases` | `CROSS_TENANT_REFERENCE_REJECTED`、`ACTOR_ROLE_MISMATCH`、`ValueError`（非法 status） |
| `get_standing_rule(*, tenant_id, approval_id, actor, now=None, verified_actor_ref=None)` | 讀取單筆規則完整投影（含已暫停／已撤回／已到期紀錄） | `CROSS_TENANT_REFERENCE_REJECTED`、`ACTOR_ROLE_MISMATCH` |
| `preview_standing_rule_impact(*, tenant_id, action, actor, now=None, approval_id=None, candidate_payload=None, expected_policy_version=None, verified_actor_ref=None)` | 支援 `CREATE`／`PAUSE`／`RESUME`／`REVOKE`，**不寫入任何狀態**（`persisted: False`）。回傳 `can_apply`、`blockers`、`overlapping_rules`、`conflicting_rules`、`not_yet_dispatched_authorizations`、`dispatched_authorizations` 與 `auto_coverage`（模擬 `find_covering_grant` 的單筆歧義規則，說明暫停衝突中一筆後哪一條 `approval_id` 會生效） | `CROSS_TENANT_REFERENCE_REJECTED`、`ACTOR_ROLE_MISMATCH`、`ValueError` |
| `pause_standing_rule(*, tenant_id, approval_id, paused_by, reason, expected_sequence, idempotency_key, now=None, verified_actor_ref=None)` | 附加 `PAUSE` 控制紀錄（不改寫 `approval_record`），回傳 `control`、`status: "PAUSED"`、`resent`、`affected_authorizations`（`NOT_YET_DISPATCHED_BLOCKED` 或 `DISPATCHED_PROCEEDS_TO_RECONCILIATION`）；同鍵同內容重送回 `resent: True` | `CROSS_TENANT_REFERENCE_REJECTED`、`ACTOR_ROLE_MISMATCH`、`VERSION_CONFLICT`、`IDEMPOTENCY_CONFLICT`、`AUTHORIZATION_REVOKED`、`AUTHORIZATION_STALE`、`ValueError` |
| `resume_standing_rule(*, tenant_id, approval_id, resumed_by, reason, expected_sequence, expected_policy_version, idempotency_key, now=None, verified_actor_ref=None)` | 重新核對操作者權限（限 `EMPLOYEE`）、原批准人 `retain_approval`、撤回狀態、效期、`expected_policy_version`、`expected_sequence` 後附加 `RESUME` 控制紀錄；保留原已使用次數不重設 | 同上（另含原批准人失權 `ACTOR_ROLE_MISMATCH`、版本不符或到期 `AUTHORIZATION_STALE`） |

### Convergence 差異同步與保留原作者

比對 `.artifacts/task-drafts/convergence`（`80612611..d2a406af`）：

- **已採納（提交 `711ea7bb`，保留原作者 `ajoe734 <169176954+ajoe734@users.noreply.github.com>`、`Original-LLM-Agent: Codex`）**：`eab0168b`、`7d0883c0`、`87bdaaf8` 之領域層差異——`Authority` 預設 fail-closed、`PostgresAuthorizationRepository` 選填 `nonce_actor_id`、`REJECTED` 必須帶選項、`_current` 對 `None` 拋 `AUTHORIZATION_STALE`、`memory.py::issue_nonce` 選填 `actor_id`、`test_policy.py::test_confirmation_only_cannot_approve_or_dispatch`。
- **未採納**：`34f1a2bb` 移除 `repository.py::__getattr__`（`tests/authorization_service_test.py` 與 `tests/eng09_fault_drill_test.py` 不在本卡 `write_scopes`，仍透過該入口匯入 `InMemoryAuthorizationRepository`）；`a004a275`／`bde3f3d6` 的 `services/application/rules.py`（應用層不在本卡範圍）。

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

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
|---|---|---|---|---|
| 重現持續規則缺少清單、影響預覽、暫停與恢復 | `services/authorization/service.py`（5 個新方法）、`repository.py`、`policy.py` | 基線 `15a63fa2` probe 回傳缺少 5 個方法（exit 1），`test_standing_rules.py` 6 failed（exit 1）；修正後 `test_standing_rules.py` 與既有授權測試 108 passed（exit 0） | `fv1-ui-operations-dev-venv/bin/python -m pytest tests/full_v1/authorization tests/authorization_service_test.py tests/eng09_fault_drill_test.py -v`（exit 0，108 passed） | 本機 VM 無 PostgreSQL，PG 實跑見 hosted CI |
| 規則讀取、跨租戶、權限拒絕與衝突預覽零寫入 | `repository.py::_AUTHORITY_REQUIRED_COMMANDS`、`service.py::preview_standing_rule_impact`、`policy.py::standing_rules_conflict` | 新增單元與 PG 案例；無權 `ACTOR_ROLE_MISMATCH`、跨租戶／切店 `CROSS_TENANT_REFERENCE_REJECTED`、預覽零寫入且標明暫停後生效規則 | 同上單元測試（exit 0）；`pytest --collect-only tests/db/full_v1_authorization/test_authorization.py tests/db/full_v1_authorization/test_standing_rule_lifecycle.py -q`（exit 0，15 collected） | PG16 `app_role`／RLS／真實 `clock_timestamp()` 待本 PR hosted `db-repository-tests` 執行確認 |
| 暫停／恢復、統一派送保護、並發與交易回滾 | `service.py::_require_grant_effective`、`pause_standing_rule`、`resume_standing_rule`、`tests/full_v1/authorization/memory.py` | 暫停阻擋簽發、使用、`precheck_before_dispatch`、`mark_dispatched`；已送出標記查核；恢復重驗權限、原批准人、效期、撤回與政策版；並發與回滾只生效一次 | `fv1-ui-operations-dev-venv/bin/python -m pytest tests/full_v1/execution tests/full_v1/publication tests/full_v1/improvement tests/full_v1/onboarding -q`（exit 0，765 passed） | 未接真實金流、外部渠道或 HTTP／瀏覽器 |
| 靜態驗證、清冊與密鑰衛生 | 未新增套件或 migration | 全數通過 | `validate_repository.py`、`check_secret_hygiene.py`、`full_v1_inventory.py`、`unittest discover -s tests/full_v1/inventory -v`（12 ok）、`eng09_preflight.py --env-file .env.example --example`（全 exit 0） | 完整 CI（`validate`、`db-migration-lifecycle`、`db-repository-tests`）於 PR 建立後對候選 SHA 執行 |
