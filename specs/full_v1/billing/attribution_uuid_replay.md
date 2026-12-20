# FV1-BILLING-DEV-11 訂單歸因的 UUID 並發重播 v1

母卡 FV1-BILLING 在合成訂單建立後、結算入帳前接回
[billing_repository.record_order_attribution](../../../db/repository/billing_repository.py)。
合併後沿用母卡候選管理與外部驗收流程。本卡未執行真實交易、供應商操作或部署。

## 鎖與資料邊界

[0013](../../../db/migrations/0013_billing_settlement_cost.up.sql) 以兩個 uuid 組成
order_attribution 主鍵，並由複合外鍵、RLS 及不可變觸發器保護歸因。
舊版以輸入字串組鎖，等價 UUID 能取得不同鎖，兩筆交易都可能查無紀錄。
修正版在呼叫端的 tenant_transaction 內新增一次 SELECT，以 PostgreSQL
`uuid::text` 統一 tenant_id 與 order_id，再沿用 _lock_keys 的交易鎖。
預設 READ COMMITTED 下，等鎖後另發查詢才能看到第一筆提交結果。
來源類別、渠道與客戶參照仍逐欄精確比較，重播保留原證據與時間。

全庫核對直接呼叫端為 tests/db/test_billing_settlement_cost.py、
tests/db/full_v1_billing/ 下的 test_business_fee_replay_and_reversal.py、
test_export.py 及[本次回歸](../../../tests/db/full_v1_billing/test_attribution_uuid_replay.py)。
均沿用原介面。record_settlement_entry 仍以已保存的歸因核對入帳。

## 可重跑證據

基線 dev `a1cace5dd1b4e25ca0f5cea17f30d68610c1611c` 僅加測試後為
`7461110c55f6f7f32456217579f28ac68ea73db2`，見[基線執行](https://github.com/ajoe734/travel-ai-platform/actions/runs/50150846384)。
修正 `1bd985ba7ac471805e7bb43e876b1a70c8703b29` 見[修正執行](https://github.com/ajoe734/travel-ai-platform/actions/runs/50151173857)。
兩次均使用 Repository validation 的 db-repository-tests，隔離 PostgreSQL 16、
正式 migration 及合成 payment_chain_factory。兩條 app_role 連線分別送出標準 UUID
與大寫無連字號表示，分別改租戶、訂單或兩者。第一筆結束前，以 pg_blocking_pids
及 pg_locks 最多觀察 5 秒，確認實際阻擋者與鎖類型。

| 驗收情境 | 正式路徑與測試 | 基線 | 修正 |
| --- | --- | --- | --- |
| 等價 UUID 同鎖、回滾後接續 | record_order_attribution、test_concurrent_attribution 的 rollback | 3 案等到 transactionid | 3 案等到 advisory，回滾後只保留第二筆 |
| 同內容並發提交 | 同函式的 replay | 3 案 order_attribution_pkey UniqueViolation | 3 案等鎖後取得完整原結果，僅一列 |
| 變更來源客戶參照大小寫 | 同函式的 conflict | 3 案同樣撞主鍵 | 3 案等鎖後拋 IdempotencyConflict，原列不變 |
| 租戶隔離、結算重播 | test_tenant_isolation_and_settlement_replay 呼叫歸因及 record_settlement_entry | 1 案通過 | 1 案通過，異租戶查無資料，外鍵拒絕錯配訂單，原租戶重播僅一筆 GMV |

`pytest tests/db -v` 基線退出 1，423 通過、9 失敗、0 略過。修正版退出 0，
432 通過、0 失敗、0 略過。兩次各有 9 則警告。修正版
`python3 scripts/validate_repository.py` 退出 0。未驗其他交易隔離層級。
最終文件提交的候選 SHA、同版 CI 及 Antigravity2 獨審由交接與 PR 追蹤。
