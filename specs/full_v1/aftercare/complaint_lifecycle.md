# 客訴跟催、明確結案與重開 v1

FV1-AFTERCARE-DEV-2 接回 FV1-AFTERCARE 的 SA FR-15、05、SM-04 與執行角色 v1.1 第 07 章。以 dev 6ede749 為基線，同步 e072561。#41（c203abf）原退款並發測試保留。母卡負責正式交易、渠道接入與外部驗收。

## 交易契約

呼叫端完成身分、案件歸屬及操作授權後，在同一個 db.tenant_transaction 內呼叫 db/repository/remedy_repository.py。寫入傳入 tenant_id、complaint_id 和讀取時的正整數 expected_revision，回傳變更後版本。RLS 加租戶條件隔離資料，先鎖客訴，再依 ID 鎖補救與關聯退款。資源不可見、版本或狀態不符拋 VersionConflict。參數或業務條件不符拋 ValueError。拒絕結案本身不寫入待辦，呼叫端須明確提交跟催與期限。

- follow_up_complaint 接受非空且去重後無重複的 unresolved_items、含時區的未來 due_at、customer_responded。明確未回覆進 WAITING_CUSTOMER，其他情形進 RESOLVING。due_complaints 以 tenant_id、含時區的 as_of 查詢目前版本到期（含當下）的待辦。active_actions 是寫入時的動作 ID 快照，結案時重新查核。
- resolve_complaint 要求非空 resolution_reason、明確空清單且補救與關聯退款均無 RESERVED、SUBMITTED、PENDING、UNKNOWN。僅此命令寫入 RESOLVED。退款回執、發放 Credit、通知或逾期都不觸發結案。未回覆保留 false，未知省略，不推論滿意。必要通知是否已送達或另有追蹤由上游納入未解事項。
- reopen_complaint 僅接受 VERIFIED 的 RESOLVED 或 CLOSED 原案。提交非空 request_id、reason、evidence（去識別的證據摘要或索引）、待辦及期限。REOPENED 清空目前 resolution，同一事件保存 previous_status、previous_resolution、expected_revision。相同租戶、客訴、請求 ID 與正規化內容重播回傳原版本，後續再結案亦不覆寫。換內容拋 IdempotencyConflict。新請求須比對當前版本。

沿用 migration 0001 的狀態限制、0009 的補救關聯及 0005 的不可變 outbox_event 業務欄位，無需新增 migration。Complaint.<狀態> 事件 schema_version 為 1，sequence 和 resource_revision 等於新版本。歷史與業務寫入共同提交或回滾。須保留事件以供到期查詢與重播。本流程不呼叫外部服務、不調整付款或 Credit 餘額。
