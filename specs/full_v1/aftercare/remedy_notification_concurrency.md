# FV1-AFTERCARE-DEV-10：補救通知首次同鍵並發

原卡：`FV1-AFTERCARE`。本文件只記錄原卡接回前可獨立驗證的 repository 修正；不發送真實通知、不執行退款，也不變更客訴結案。

## 問題與修正邊界

`0009_remedy_credit_complaint.up.sql` 已以 `UNIQUE (tenant_id, business_key)` 定義正式通知冪等鍵。修正前 `record_remedy_notification` 先 `SELECT ... FOR UPDATE`，查無資料時直接 `INSERT`。兩個隔離交易首次使用同一鍵時都可查到空結果，後提交者因唯一鍵衝突而讓整個呼叫端交易失效，無法進入原有的動作比對或終態保護。

修正僅在 `db/repository/remedy_repository.py:record_remedy_notification`：

- 以該正式唯一鍵 `INSERT ... ON CONFLICT (tenant_id, business_key) DO NOTHING RETURNING id` 仲裁首次寫入；不攔截其他完整性錯誤。
- 發生指定鍵衝突後才 `SELECT ... FOR UPDATE` 讀取勝出列，並以 `uuid.UUID` 的值（非字串拼寫）比對 `remedy_action_id`。
- 相同動作依既有規則更新尚未送達的狀態；`DELIVERED` 維持終態及首次送達證據。不同動作仍拋出 `IdempotencyConflict`，不更新原列。

## 驗收與證據

前一候選 `347b01a6336536d84391dc83502ebd03fcc41530` 的 hosted
`db-repository-tests` 已跑完：917 項通過，唯一失敗是本表的主鍵衝突證明。
失敗並非 repository 吞掉完整性錯誤，而是測試在 `pytest.raises` 中先吃掉
`UniqueViolation`，使巢狀 savepoint 在 `RELEASE` 時仍處於 aborted 狀態。
後續候選把例外捕捉移到 savepoint 外，讓其先 rollback；保留同一正式 repository
呼叫、主鍵衝突與勝出列不變的斷言。來源：GitHub Actions run
`50603530011`、job `156143626542`。

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、結果與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| 首次同鍵同動作只留一列，兩交易均可繼續使用 | `remedy_notification` 的 `(tenant_id, business_key)` 唯一鍵；`record_remedy_notification`；`test_first_same_key_insert_keeps_one_row_and_both_connections_continue` | 舊版靜態路徑：兩次 `SELECT ... FOR UPDATE` 均為空後，第二個裸 `INSERT` 會報唯一鍵違反並中止其交易。修正版以指定鍵衝突仲裁，兩個實際 `app_role` 連線都在呼叫後執行 `SELECT 1`，且只斷言一列。 | `pytest tests/db/full_v1_aftercare/test_remedy_notification_concurrency.py -v`；正式 PostgreSQL fixture 的執行待 hosted CI。 | 此 VM 沒有本機 PostgreSQL，不能在此執行兩連線案例。 |
| 交換提交結果 | `test_waiting_same_key_insert_wins_after_first_transaction_rolls_back` | 第一交易刻意 rollback，等待中的第二交易重新取得插入權並提交；驗證不是吞錯後留下失效 transaction。 | 同上。 | 同上。 |
| 等價 UUID 重播、不同動作拒絕且不污染原列 | `record_remedy_notification` 的 `UUID(...)` 值比較；`test_notification_replay_compares_remedy_action_uuid_values`、`test_notification_conflicting_action_is_rejected_without_changing_original` | 舊版以 `str(existing[0]) != str(request)` 比較，upper／compact UUID 會誤判。修正版接受兩種等價表示；不同 UUID 仍拋出 `IdempotencyConflict`，並讀回原始 `DELIVERED` 證據。 | 同上。 | 同上。 |
| 非指定完整性錯誤不得吞掉 | `record_remedy_notification` 的指定衝突目標；`test_notification_primary_key_conflict_is_not_treated_as_business_key_replay` | 同一 notification UUID 搭配不同 business key 仍由主鍵違反中止內層 statement；不能被當作 business-key 重播。測試讓預期例外先由 savepoint rollback，再由 pytest 接收，保留外層交易可讀取勝出列。 | `pytest tests/db/full_v1_aftercare/test_remedy_notification_concurrency.py -v`（hosted CI）；同 SHA 先前全套 DB CI 的其餘 917 項通過，僅此測試因錯誤捕捉在 savepoint 內而失敗。 | 此 VM 沒有本機 PostgreSQL，不能在此執行兩連線案例。 |
| DELIVERED 保留第一次證據；跨 tenant 隔離；客訴結案回歸 | `test_delivered_keeps_first_evidence_after_late_pending_and_failed`、`test_same_business_key_is_isolated_by_tenant`；既有 `tests/db/test_credit_remedy.py` | `DELIVERED` 後的 `PENDING`、`FAILED` 不更新 state/evidence；兩個 tenant 可各用同一 business key。`test_credit_remedy.py` 覆蓋既有客訴 follow-up／resolution 邏輯。 | `pytest tests/db/full_v1_aftercare/test_remedy_notification_concurrency.py tests/db/test_credit_remedy.py -v`；repository 靜態檢查 `python3 scripts/validate_repository.py`。 | DB 測試需 hosted PostgreSQL；本機只可執行語法與 repository 靜態檢查。 |

接回位置：原卡 `FV1-AFTERCARE` 的 repository／DB 驗收。候選 handoff 必須鎖定同一 SHA，並由 Antigravity 獨立審查與 hosted `db-repository-tests` 再確認。
