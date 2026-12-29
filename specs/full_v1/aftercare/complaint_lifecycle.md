# 客訴跟催、明確結案與重開 v1

FV1-AFTERCARE-DEV-2 接回 FV1-AFTERCARE 的 SA FR-15、05、SM-04 與執行角色 v1.1 第 07 章。以 dev 6ede749 為基線，同步 e072561。#41（c203abf）原退款並發測試保留。母卡負責正式交易、渠道接入與外部驗收。

## 交易契約

呼叫端完成身分、案件歸屬及操作授權後，在同一個 db.tenant_transaction 內呼叫 db/repository/remedy_repository.py。寫入傳入 tenant_id、complaint_id 和讀取時的正整數 expected_revision，回傳變更後版本。RLS 加租戶條件隔離資料，先鎖客訴，再依 ID 鎖補救與關聯退款。資源不可見、版本或狀態不符拋 VersionConflict。參數或業務條件不符拋 ValueError。拒絕結案本身不寫入待辦，呼叫端須明確提交跟催與期限。

- follow_up_complaint 接受非空且去重後無重複的 unresolved_items、含時區的未來 due_at、customer_responded。明確未回覆進 WAITING_CUSTOMER，其他情形進 RESOLVING。due_complaints 以 tenant_id、含時區的 as_of 查詢目前版本到期（含當下）的待辦。active_actions 是寫入時的動作 ID 快照，結案時重新查核。
- resolve_complaint 要求非空 resolution_reason、明確空清單且補救與關聯退款均無 RESERVED、SUBMITTED、PENDING、UNKNOWN。僅此命令寫入 RESOLVED。退款回執、發放 Credit、通知或逾期都不觸發結案。未回覆保留 false，未知省略，不推論滿意。其他未解爭議及跟催事項由上游明列。
- reopen_complaint 僅接受 VERIFIED 的 RESOLVED 或 CLOSED 原案。提交非空 request_id、reason、evidence（去識別的證據摘要或索引）、待辦及期限。REOPENED 清空目前 resolution，同一事件保存 previous_status、previous_resolution、expected_revision。相同租戶、客訴、請求 ID 與正規化內容重播回傳原版本，後續再結案亦不覆寫。換內容拋 IdempotencyConflict。新請求須比對當前版本。

沿用 migration 0001 的狀態限制、0009 的補救關聯及 0005 的不可變 outbox_event 業務欄位，無需新增 migration。Complaint.<狀態> 事件 schema_version 為 1，sequence 和 resource_revision 等於新版本。歷史與業務寫入共同提交或回滾。須保留事件以供到期查詢與重播。本流程不呼叫外部服務、不調整付款或 Credit 餘額。

### FV1-UI-TRAVELER 結果通知與退款追蹤 v1.2

本段以 `80612611`（#564）為基線，接續下方 v1.1 交回的項目。v1.1 的檔案盤點與驗收紀錄保留當時版本。
這個整合草稿沿用共用授權契約的預設拒絕，`_ConsentAuthority` 只提供本次的同意查回。

- 商家查看可用操作與提交結案時各自呼叫 `resolution_blockers`。同一補救若有多項未完成責任只列一次。既有 Credit 若無結果通知責任，沿用原補救與退款判定。
- [商家旅程](../../../services/application/journey.py)與[旅客原單](../../../services/application/traveler.py)的 `refunds[].notification` 共用 `result_notification_state`。
  只接受同據點、同一退款補救動作、業務鍵為 `result:<動作 UUID>` 的通知。缺列、錯鍵或無有效送達證據時回傳 `null`，
  保留原退款列、金流狀態與已知的 `PENDING` 或 `FAILED`。回應不帶內部通知證據。
- [復原清單](../../../db/repository/ops_repository.py)在應有通知卻無法查證時將通知列為 `UNKNOWN`。沿原鍵查核，不能據此重做補救或退款。
  API 操作見[商家與旅客契約](../application/README.md)。瀏覽器、實機與外部通知驗收仍須在授權環境取得當次收據。

### FV1-UI-TRAVELER-DEV-2 售後授權、結果通知證據與客訴結案一致性補充 v1.1

原卡 `FV1-UI-TRAVELER` 保留原交付與外部驗收；本補充僅收斂可獨立驗證的後端契約與測試，不修改原卡、`services/authorization/*` 或 `VOICE-E2E-TRAVEL-01-DEV-71` 持有的 `services/application/*`。

- **基準與草稿比對**：基線 `origin/dev` `4b47701e21a26d539c10ce2bedc47c66f7b9b96f`；取回本庫 `codex/fv1-application-integrated-draft`（`e2366e2487cc0c00d6cf33532cbaa68a6befccf8`）逐檔比對並接回（保留 Codex 作者 `ajoe734` 與 cherry-pick 來源）：
  - `4f5eb745`（僅 `resolution_blockers` 抽取）、`7584bc0e`（送達證據檢查、`_now`、去重）、`5790850a`（`LEFT JOIN LATERAL` 補齊缺通知列與非物件證據檢查）、`b8fe83a4`（共用 `result_notification_state` 與 `Aftercare.progress`）、`14335c55`（`_ConsentAuthority`、明確決策與租約拒絕）。
  - `02768d05` 與 `14335c55` 的 diff 完全等價（`IDENTICAL`），未重套。
  - 未引入草稿分支上尚未交付的 `services/authorization/policy.py` 與 `services/authorization/repository.py` 共用授權變更；`_ConsentAuthority` 直接明確實作 `permits -> False`、`current -> None`、`confirmation` 限當次 `(tenant, evidence_ref)`（含拒絕空白或非字串 `evidence_ref`）。
- **結果通知與結案鎖定契約**（依[售後服務](application.md)與[商家客訴操作](../application/README.md)）：
  - `result_notification_state(state, evidence)`：`state == "DELIVERED"` 且 `evidence` 非 `dict` 或為空物件 `{}` 時回傳 `None`，其餘狀態照原值回傳（`PENDING`、`FAILED`、`None` 保留）。
  - `record_remedy_notification`：寫入 `DELIVERED` 前檢查 `result_notification_state(state, evidence) is not None`，無效或非物件證據於執行 SQL 前拋 `ValueError`。同鍵衝突時在同一 `FOR UPDATE` 列鎖讀取 `remedy_action_id, state, evidence`；既有 `DELIVERED` 且證據有效時維持不可逆並保留首次有效證據，任何遲到的 `PENDING`／`FAILED` 或第二次 `DELIVERED` 均不得覆寫。既有 `DELIVERED` 列若 `evidence` 為 `NULL`、`{}`、布林、字串或陣列等無效值，僅允許同租戶、同動作、同鍵且已驗證、具非空物件證據的 `DELIVERED` 回執補正一次；遲到 `PENDING`／`FAILED` 不覆寫，不重做補償。
  - **缺列／錯鍵拒絕與補列責任**：`delivery_receipt` 以 `FOR UPDATE` 鎖定既有 `remedy_notification` 列，遇到缺列或業務鍵不符（非 `result:<動作 UUID>`）時明確拋出 `ValueError("通知不存在")`，絕不自動造列或觸發補償。缺列／錯鍵的補列責任歸屬原售後執行流程或受控維運查核：須先核對 `aftercare.*` 補救與原始結果事件，再經 `remedy_repository.record_remedy_notification` 寫入對應 `result:<動作 UUID>` 列（不重送供應商或帳本寫入），待可信來源驗證送達回執後方可結案。
  - `resolution_blockers(conn, *, tenant_id, complaint_id, expected_revision)`：沿用 `_open_actions` 鎖定同租戶客訴、補救與關聯退款，再以 `LEFT JOIN LATERAL (... FOR UPDATE OF n) notice ON true` 保留缺通知列且僅鎖定既有的 `result:<動作 UUID>` 通知。根任務 `operation` 以 `aftercare.` 開頭且狀態為 `SUCCEEDED` 或 `FAILED` 者必備有效 `DELIVERED` 結果通知；舊補救只檢查原有結果通知。阻擋 ID 以 `dict.fromkeys` 去重。`resolve_complaint` 改呼叫 `resolution_blockers` 與 `_now`；`follow_up_complaint` 維持呼叫 `_open_actions` 以保留既有 `active_actions` 語意。
  - `_now(conn)`：驗證 `clock_timestamp()` 回傳含時區的 `datetime`，否則拋 `RuntimeError("database clock unavailable")` 並拒絕變更客訴。
  - `Aftercare.progress`：一併讀取 `n.evidence` 並透過 `remedies.result_notification_state(notice, evidence)` 投影 `delivery`；證據無效時 `delivery` 為 `None` 且 `complete` 為 `False`，不洩漏內部 `evidence`。`FAILED` 退款即使 `delivery == "DELIVERED"`，`complete` 仍為 `False`。
  - `Aftercare._proofs`、`claim_attempt`、`delivery_receipt`：缺少或變動 `decision_request` 時明確拋 `ValueError`；檢查 `verified_actor_ref` 為非空白字串；先取得 `consent_ref` 再以 `_ConsentAuthority` 建立 `PostgresAuthorizationRepository`；`claim_attempt` 明確拒絕無租約或內容不符；`delivery_receipt` 先驗證 `receipt` 為 `dict` 並安全讀取欄位與合法狀態。

#### 刪改清單

| 檔案 | 刪除／取代 | 新增／保留 |
| --- | --- | --- |
| `db/repository/remedy_repository.py` | 移除 `resolve_complaint` 內漏掉缺通知列的 `JOIN remedy_notification ... AND n.state<>'DELIVERED'` 舊查詢、`record_remedy_notification` 只看狀態忽略 `evidence` 的早退判斷，以及三處未檢查時區與空值的 `clock_timestamp().fetchone()[0]` | 新增 `result_notification_state`、`_now`、`resolution_blockers`；`record_remedy_notification` 補送達證據驗證與同一 `FOR UPDATE` 列鎖讀取 `evidence` 並支援舊無效證據單次補正（保留首次有效證據，對齊 `186b1457`）；`resolve_complaint` 統一改用 `resolution_blockers` |
| `services/aftercare/service.py` | 移除 `Aftercare._proofs` 將原始 `self.authority` 直接交給 `PostgresAuthorizationRepository` 的未限縮傳遞，以及 `Aftercare.progress` 只看 `n.state` 的舊查詢 | 新增 `_ConsentAuthority` 明確預設拒絕；`Authority.confirmation` 型別補 `| None`；`Aftercare._proofs` 補 `verified_actor_ref` 型別與明確決策檢查；`Aftercare.progress` 共用 `result_notification_state`；`claim_attempt` 明確條件拒絕；`delivery_receipt` 補 `dict` 與狀態檢查 |
| `specs/full_v1/aftercare/complaint_lifecycle.md` | 更新 `resolve_complaint` 舊敘述，並更正先前誤列草稿檔為現有檔案的盤點（F4） | 新增本節契約補充、缺列／錯鍵補列責任、刪改清單、區分現存與草稿的讀寫端盤點、逐項對應 F1–F4 的 §0.7 證據表與母卡交回清單 |
| `tests/full_v1/aftercare/test_complaint_lifecycle.py` | 無刪除 | 新增證據空值／非物件型別、`DELIVERED` 不可逆、舊無效證據單次補正與二次回執不覆寫、未驗證／空證據回執拒絕、`Aftercare.progress` 證據投影（對齊 6/7 欄 mock）、`resolution_blockers` 去重與舊資料相容、缺少／無時區資料庫時間測試 |
| `tests/full_v1/aftercare/test_service_authority.py` | 無（對齊 `56a92ff0`／`c8aea49b`，未重套） | 新增 `_ConsentAuthority` 限縮驗證、缺決策／撤權／無確認／空白與非字串確認鍵、逐項核對確認與派送拒絕原因並驗證租約實際受測、`Aftercare.execute` 拒絕且無 provider 寫入測試 |
| `tests/db/full_v1_aftercare/test_application.py` | 修正 `test_failed_complaint_refund_still_waits_for_result_delivery` 對 `FAILED` 退款 `complete` 誤判；拆分 F2 獨立案例並先走既有 `complaints.transition` 與 `service.progress` | 新增缺列、錯鍵（含 `delivery_receipt` 拒絕「通知不存在」）、無效證據 `progress` 與補正結案、有效證據正向對照；沿 `a3433137` 擴充缺決策／確認／有權限但換人／失權／跨店／派送與查核租約忙碌／過期原單版本拒絕且無額外供應商呼叫與帳本寫入之隔離 PG 測試 |
| `tests/db/full_v1_aftercare/test_remedy_notification_concurrency.py` | 無刪除 | 新增 `test_uncommitted_delivery_receipt_blocks_resolution_until_commit_or_rollback`（雙連線 `pg_blocking_pids` 驗證鎖等待、提交後成功、回滾後拒絕，並驗過期版本與跨店 `VersionConflict` 無狀態／事件／帳本寫入）與 `test_legacy_delivered_without_evidence_repairs_once_and_ignores_late_non_delivery` |

#### 全部售後讀寫端盤點

明確區分「本分支現存檔案」與「僅存於草稿分支 `codex/fv1-application-integrated-draft`（本候選與 `dev` 主線目前無此檔）」：

| 位置 | 存在狀態 | 讀寫角色 | 本卡處置 |
| --- | --- | --- | --- |
| `db/repository/remedy_repository.py` | 本分支現存 | 結果通知寫入、客訴跟催／結案／重開／到期查詢 | 已統一 `result_notification_state`、`resolution_blockers`、`_now` 與 F1 單次補正 |
| `services/aftercare/service.py` | 本分支現存 | `Aftercare` 試算、執行、查核、進度、投影核對、`delivery_target`、`delivery_receipt` | 已補 `_ConsentAuthority`、`result_notification_state`、明確決策／租約與回執檢查 |
| `services/aftercare/complaints.py` | 本分支現存 | `Complaints.intake`、`investigate`、`transition` | 沿用 `repo.resolve_complaint`／`follow_up_complaint`／`reopen_complaint`，自動套用新規則，無須修改 |
| `services/aftercare/thread_tools.py`、`services/conversations/agent.py` | 本分支現存 | `_ThreadAftercare`／`AgentAftercare` 子類 | 繼承 `Aftercare._proofs`／`claim_attempt`／`progress`，自動套用新規則，無須修改 |
| `services/application/journey.py`（第 72 行） | 本分支現存 | 工作總覽退款通知投影 | 目前直接輸出 `n.state AS notification`，未經過 `result_notification_state(n.state, n.evidence)`，無效證據舊 `DELIVERED` 列仍會顯示 `DELIVERED`；不在本卡 `write_scopes`，交回母卡 `FV1-UI-TRAVELER` 接續 |
| `services/application/refunds.py` | 本分支現存 | 原路全退應用入口 | 不在本卡 `write_scopes`，交回母卡串接 |
| `db/repository/ops_repository.py`（`recovery_backlog`） | 本分支現存 | 維運待辦清單 | 目前僅篩 `m.state IN ('PENDING','FAILED')`，未含缺列或無效證據 `DELIVERED` 列；不在本卡 `write_scopes`，交回母卡核對是否同步接入 `result_notification_state` |
| `services/application/traveler.py`、`services/application/complaints.py` | **僅存於草稿分支** `codex/fv1-application-integrated-draft`（本候選無此二檔） | 旅客原單退款投影、商家客訴端點草稿 | 未納入本候選，屬草稿規劃端點；留待母卡／後續應用層卡片接入 |

#### §0.7 驗證與重現證據表

外部供應商、金流與通知渠道皆採 mock；隔離 PostgreSQL 16 使用正式 migration 與 `app_role`。PR 執行檢出的是分支與 `dev` 合併後提交，以下明分「實際檢出 SHA」與「PR head SHA」。首輪獨審來源：Claude 退修 `d65c336a`（F1–F4）。

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| F1：已驗證有效回執補正無效證據舊送達列並保留首次有效證據 | `db/repository/remedy_repository.py`：`record_remedy_notification`（同一 `FOR UPDATE` 列鎖讀取 `evidence`，對齊 `186b1457`）；`tests/full_v1/aftercare/test_complaint_lifecycle.py`、`tests/db/full_v1_aftercare/test_application.py`、`tests/db/full_v1_aftercare/test_remedy_notification_concurrency.py` | Hosted PG 16 基線（PR #564 head `e642c5c7`、PR 合併結果實際檢出 `6fd41fd` 合併至 `5c6a52217298b286666e2f057cb30788bb0873c5`）：`test_record_remedy_notification_rejects_invalid_delivery_evidence` 5 例皆敗於 `Failed: DID NOT RAISE <class 'ValueError'>`；`test_legacy_delivered_without_evidence_repairs_once_and_ignores_late_non_delivery` 敗於 `AssertionError: assert ('DELIVERED', None) == ('DELIVERED', {'receipt': 'first-valid'})`；`test_invalid_delivery_evidence_blocks_resolution_and_repairs_via_receipt` 5 例皆敗於 `Failed: DID NOT RAISE <class 'ValueError'>`。修正版：本機 `tests/full_v1/aftercare` `89 passed / 0 failed`，確認僅於首次有效 `DELIVERED` 發出 1 筆 `UPDATE`，後續 `DELIVERED`/`PENDING`/`FAILED` 均不覆寫；未驗證／空證據回執皆拒於 SQL 前 | Hosted PG 16 基線 run `52054532344` / `db-repository-tests` job `160953107938`（退出 1，全庫 `21 failed, 1526 passed, 0 skipped`；售後 DB `21 failed, 147 passed`），`db-migration-lifecycle` job `160953108153` `success`；本機 venv Python 3.12（`tests/full_v1/aftercare` `89 passed / 0 failed`，退出 0）；修正版隔離 PG 16 由核准後同 SHA `ci-full` 驗證 | 外部通知渠道與回執驗簽採 mock |
| F2：分開驗缺列、錯鍵、無效證據與有效對照，排除 mock 欄數與缺方法假反例 | `tests/db/full_v1_aftercare/test_application.py`、`tests/full_v1/aftercare/test_complaint_lifecycle.py` | Hosted PG 16 基線（`e642c5c7` / 實際檢出 `6fd41fd`）：`test_wrong_key_result_notification_blocks_progress_and_resolution` 1 例與 `test_missing_result_notification_row_blocks_progress_and_resolution` 2 例（`aftercare.credit_grant-SUCCEEDED`、`aftercare.refund-FAILED`）皆實敗於舊版 `complaints.transition` 錯誤允許結案（`Failed: DID NOT RAISE <class 'ValueError'>`，無 `AttributeError` 遮蔽）；`test_invalid_delivery_evidence_hides_delivery_in_progress` 5 例（`None`、`{}`、`true`、`"receipt"`、`["receipt"]`）皆敗於舊版 `Aftercare.progress` 錯誤回傳 `'DELIVERED'` 而非 `None`；正向對照 `test_valid_delivery_evidence_allows_progress_and_resolution` 與 `test_complaint_credit_waits_for_delivery` 皆 `PASSED`。舊 `2fd61f06` run `52046749366` / job `160928058784` 因先呼 `resolution_blockers` 與 7 欄 mock 遮蔽，已不作為業務反例依據 | Hosted PG 16 基線 run `52054532344` / job `160953107938`（退出 1，全庫 `21 failed, 1526 passed, 0 skipped`；售後 DB `21 failed, 147 passed`）；本機 venv Python 3.12（`tests/full_v1/aftercare` `89 passed / 0 failed`，退出 0）；修正版隔離 PG 16 由核准後同 SHA `ci-full` 驗證 | 舊 `2fd61f06` run 僅留存歷史紀錄，反例依據以 `52054532344` / `160953107938` 為準 |
| F3：雙連線 PG 通知鎖等待與提交／回滾驗證，以及授權／租約／跨店／過期版本無額外寫入 | `tests/db/full_v1_aftercare/test_remedy_notification_concurrency.py`、`tests/db/full_v1_aftercare/test_application.py`（對齊 `a3433137`） | Hosted PG 16 基線（`e642c5c7` / 實際檢出 `6fd41fd`）：`test_uncommitted_delivery_receipt_blocks_resolution_until_commit_or_rollback` 中 `PENDING` 2 例 `PASSED`，`DELIVERED` 無證據（`evidence=None`）2 例（commit／rollback）皆實敗於 `Failed: second notification write finished before first transaction released`（證明舊版 `WHERE n.state<>'DELIVERED'` 略過無效證據列且未等待未提交通知鎖）；正向對照 `test_missing_decision_confirmation_or_lease_rejects_without_provider_writes` `PASSED`。修正版補齊情境 1–6（缺決策、缺確認、有權限換人、失權、跨店、派送租約忙碌、查核租約忙碌，以及過期原單版本以餘額內金額 `20` 驗證拒絕且無新增供應商呼叫或帳本寫入） | Hosted PG 16 基線 run `52054532344` / job `160953107938`；本機無 PostgreSQL，僅執行 `pytest tests/db/full_v1_aftercare --collect-only -q`（`168 tests collected / 0 errors`，退出 0）；修正版隔離 PG 16 實跑由核准後同 SHA `ci-full` 驗證 | 本機 VM 無本機 PG，依賴 hosted `db-repository-tests` |
| F4：區分草稿檔與現存呼叫端，明列 `journey.py` 投影與缺列補列責任 | `specs/full_v1/aftercare/complaint_lifecycle.md` | 已更正讀寫端盤點：標明 `services/application/traveler.py`、`services/application/complaints.py` 僅存於草稿分支 `codex/fv1-application-integrated-draft`；明列現存 `services/application/journey.py` 第 72 行仍直接輸出 `n.state` 交母卡接續；明列 `delivery_receipt` 缺列／錯鍵拒絕與補列責任 | `python3 scripts/validate_repository.py`（12 原檔、1622 連結、5 JS，退出 0；未對草稿檔建立相對超連結，無斷鏈） | `journey.py` 與 `ops_repository.py` 不在本卡 `write_scopes`，待母卡處理 |
| 驗收 1–3：授權限縮、證據驗證、重播防重與客訴結案獨立 | `services/aftercare/service.py`、`db/repository/remedy_repository.py` | 基線 `e642c5c7`：`test_service_authority.py` 5 failed / 15 passed；修正版：`tests/full_v1/aftercare` `89 passed / 0 failed`，`aftercare+authorization+billing+application` `282 passed / 0 failed`（對齊 `56a92ff0`／`c8aea49b`，未重套） | 本機 venv Python 3.12（退出 0）；PR #564 基線 run `52054532344` / `160953107938` 與 `160953108153` 已收證 | 未接真實員工目錄、PSP 與通知渠道 |
| 驗收 4–5：隔離 PG 同候選完整 CI 與異家獨審通過並交回母卡 | 本節與 PR #564 | 本機 `validate_repository.py`（12 原檔、1622 連結、5 JS）、`check_secret_hygiene.py`、`git diff --check origin/dev` 均退出 0；`tests/db/full_v1_aftercare --collect-only` `168 tests collected / 0 errors` | 交審 `Claude`；已回填 `52054532344` / `160953107938` 基線結果並推送修正版，核准後由派工器觸發同 SHA `ci-full` | 尚未合併、未完成外部驗收 |

#### 交回母卡 `FV1-UI-TRAVELER` 尚待項目

本卡合併後，請母卡 `FV1-UI-TRAVELER` 保留原前置相依 `FV1-UI-THREAD-CONTENT` 與實機驗收要求，接續完成：
1. 現存 `services/application/journey.py`（第 72 行）退款通知投影改用 `remedy_repository.result_notification_state(n.state, n.evidence)`，避免將無效證據舊 `DELIVERED` 列顯示為 `DELIVERED`。
2. 核對 `db/repository/ops_repository.py` `recovery_backlog` 是否需同步納入缺通知列與無效證據 `DELIVERED` 列。
3. 工作台 UI 與正式 API 串接（含現存 `services/application/refunds.py`、`clients/full_v1/`，以及草稿分支規劃之 `services/application/traveler.py`、`services/application/complaints.py`）。
4. 雙角色三瀏覽器驗收 J-09（對照 `tests/db/full_v1_integration/test_application_journey.py`）、改版重取同意、組合容量、原路退款、交付補送、客訴重開、重啟防重及跨店拒絕，並更新 `docs/ux/unified-conversation/interaction-evidence.md`。
5. 設計規格核對、實機測試，以及真實供應商／真實 PSP／真實通知渠道外部驗收（本卡未執行）。

## 驗收紀錄

以下 run 均在 GitHub Actions Repository validation 的 db-repository-tests 以 PostgreSQL 16、正式 migration、租戶角色執行 `pytest tests/db -v`。外部付款回應採 MOCK。完整 DB job 均退出 1，以下逐項區分結果。

| 情境及依據 | 舊版重現 | 修正後與限制 |
| --- | --- | --- |
| 退款成功仍有主張、沉默與未完補救，resolve_complaint / follow_up_complaint | 2f4ea78，run 50067714101，三種狀態均未拒絕有爭議的結案 | 46964e6，run 50068282019，三例通過。due_complaints 只取當前期限，改期與結案後舊期限失效 |
| 版本競爭、跨租戶、重播與保留原結案，reopen_complaint / _record | 同一舊 run 缺 expected_revision，未進入競爭，當時亦無重開入口 | 同一修正 run 客訴 7 過、0 略過，含獨立連線同版結案與重開各一勝、同請求並發只新增一筆、再結案後重播、回滾與跨租戶拒絕。#41 四例通過。全庫 134 過、2 敗、0 略過 |
| 補救已成功但正式 refund 仍 PENDING，_active_actions | f9024ee，run 50069069841，LAGGING 未拒絕結案，151 過、3 敗、0 略過 | 3320658，run 50069221132，LAGGING 通過，152 過、2 敗、0 略過 |
| 舊呼叫相容與 Credit 邊界 | tests/db/test_credit_remedy.py 的 test_notification_failure_does_not_close_complaint 與 test_delivered_notification_is_monotonic_and_closeout_rejects_unlisted_active_remedy | 3320658 兩例缺 expected_revision，三處呼叫待擴範圍。保留通知失敗、送達不可逆及未列待辦拒絕斷言，改驗 PENDING Credit 留待跟催 |

本機 Python 3.12 執行 `python -m pytest tests/full_v1/aftercare -q` 10 過、0 略過，`python3 scripts/validate_repository.py` 通過，均退出 0。新增 CLOSED 驗證案例後本機 `python -m pytest tests/db -q` 因未設定隔離資料庫連線，155 略過、0 過。以對應提交的 hosted job 為準。

### 78ce6ec6fc2a8f65b5babc212da99238f00b9ff3 回歸定位

[PostgreSQL 16 job 154360836068](https://github.com/ajoe734/travel-ai-platform/actions/runs/50069464704/job/154360836068) 執行 `pytest tests/db -v` 退出 1，153 過、2 敗、0 略過。客訴 9 過，含舊 CLOSED 案件的驗證限制及同版競爭，#41 退款並發 4 過。同次 validate 與 db-migration-lifecycle 通過。兩個失敗均在參數綁定時拋出缺少 expected_revision 的 TypeError。以下是 tests/db/test_credit_remedy.py 待擴範圍後的最小修正與驗證方式。

- 第 321 行通知失敗後仍有旅客待回覆事項。保留原通知失敗後未結案的查核。以讀得的 revision 驗證帶待辦結案遭拒，再以同版呼叫 follow_up_complaint，確認 WAITING_CUSTOMER、resolution 為空及到期可查原待辦。
- 第 357 行保留 DELIVERED 不被遲到的 FAILED 覆寫及空待辦結案遭拒的查核，傳入讀得的 revision。第 359 行目前因前一呼叫失敗而未執行。即使列出 PENDING Credit 仍不得結案，應改驗跟催後 RESOLVING、版本只增一、resolution 為空及 due_complaints 回傳期限、待辦與該動作 ID。
- 先跑 `pytest tests/db/test_credit_remedy.py -k 'notification_failure or delivered_notification'`，再跑全庫。不可省略版本比對或將未完成的補救視為結案。此兩例尚未修正，原卡外部驗收未執行。

### 擴大測試範圍後的回歸（2026-12-17）

依 Supervisor 對 FV1-AFTERCARE-DEV-2 的回派，接續 a08d0fd 並合併 dev b7a9753。以下結果取代上節待修狀態。兩次均以 Repository validation 的隔離 PostgreSQL 16 執行 `pytest tests/db -v`。工作流程不接受篩選參數，兩例依完整測試的逐例輸出核對。

| 觸發情境與正式入口 | [0f7eda0 基線](https://github.com/ajoe734/travel-ai-platform/actions/runs/50073585986/job/154375231998) | [0cad2bf 修正](https://github.com/ajoe734/travel-ai-platform/actions/runs/50073844126) |
| --- | --- | --- |
| 退款通知失敗、旅客未回覆 | 原第 321 行缺 expected_revision | test_notification_failure_does_not_close_complaint 通過。帶待辦結案遭拒，跟催進 WAITING_CUSTOMER |
| 通知送達後收到遲來的失敗回報，Credit 尚在 PENDING | 原第 357 行缺版本，第 359 行未執行 | test_delivered_notification_is_monotonic_and_closeout_rejects_unlisted_active_remedy 通過。保留 DELIVERED，列出與省略待辦均拒絕結案，跟催維持 RESOLVING 並可查原動作 ID |
| 結案與重開競爭、租戶隔離、重播與退款並發 | 全庫 163 過、2 敗、0 略過，退出 1 | 全庫 165 過、0 敗、0 略過，退出 0，含客訴 9 例及 #41 的 4 例。validate 與 db-migration-lifecycle 均通過 |

tests/db/test_credit_remedy.py 的 _assert_complaint_follow_up 讀取原版本，逐次核對 resolve_complaint 遭拒後狀態、版本和 resolution 不變。follow_up_complaint 使用同一版本，僅增一版且 resolution 仍空，以 due_complaints 核對到期時間、待辦與動作。全庫搜尋確認三處舊呼叫已換成上述共用查核。

本機 Python 3.12 執行 `pytest tests/db/test_credit_remedy.py -k 'notification_failure or delivered_notification' -q` 修正前後各 2 略過，修正後 `pytest tests/db/full_v1_aftercare -q` 13 略過，`python -m pytest tests/db -q` 165 略過，均因無本機隔離連線。`python -m pytest tests/full_v1/aftercare -q` 10 過、0 略過，`python3 scripts/validate_repository.py` 通過，以上命令均退出 0。最終候選另以 PR 同 SHA 檢查為準。未操作真實交易、通知渠道或部署。
