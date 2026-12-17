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
