# FV1-BILLING-DEV-16 業務費重播的契約生效時間

基線 `3898c648be85c7ff6928364eaa6fea76582b16fa` 含指定的 `e58537ff`。
依 [ENG-12](../../billing/README.md) 與 [0013](../../../db/migrations/0013_billing_settlement_cost.up.sql)，
本次修訂[原生效邊界](contract_effective_boundary.md)中相符重播直接回傳的行為。

## 正式入口與接回位置

[record_business_fee](../../../db/repository/billing_repository.py) 在 `tenant_transaction` 內沿用 UUID 正規化、
租戶與業務鍵的交易鎖，以及 `(tenant_id, operation, business_key)` 唯一限制。
既有列的契約版本、request_hash、用量種類、數量、單位、金額、幣別或尺度不同時，
仍先拋出 `IdempotencyConflict`，包括改用尚未生效的其他版本。

新增與內容相符的重播共用一次查詢。PostgreSQL 以 `timestamptz` 比較指定租戶及版本的
`effective_at <= occurred_at`，無可用快照則拋出 `RepositoryError`。
0013 禁止修改或刪除快照，新增使用查詢已驗證的時刻，幣別仍受複合外鍵約束。
合法重播回傳原列，重試時間與證據不覆寫原值，也不納入業務鍵。

基線搜尋呼叫端僅有 `tests/db/test_billing_settlement_cost.py` 與
`tests/db/full_v1_billing/` 下的契約邊界、重播與沖回、UUID、整數型別測試。
合成 seed 和 schema 測試另有直接寫表。合併後由 FV1-BILLING 在實際工作結果入帳時，
以可信租戶、契約版本、業務鍵、請求摘要、發生時間、證據及依約費用呼叫上述入口。
未變更母卡候選，未執行真實交易、供應商驗收或部署。

## 驗證紀錄

[回歸案例](../../../tests/db/full_v1_billing/test_business_fee_effective_replay.py) 在兩版相同。
既有 Repository validation 以 PostgreSQL 16、正式 migrations、app_role、合成資料執行
`pytest tests/db -v`，包含完整帳務測試。

- [修前 a192b179813d676661c26c6cb7465c08e292454a](https://github.com/ajoe734/travel-ai-platform/actions/runs/50180249325/job/154750950283) 退出 1，586 通過、2 失敗、9 警告。
- [修後 34320536fc0caeba28ffe27e56829146862b5fdb](https://github.com/ajoe734/travel-ai-platform/actions/runs/50180586136/job/154752102936) 退出 0，588 通過、9 警告，含上述兩處帳務測試 137 項。兩輪無跳過。

| 驗收項 | 對應案例與判定位置 | 修前 → 修後（命令與版本見上） | 限制 |
| --- | --- | --- | --- |
| 只改發生時間 | test_only_occurrence_moves_before_contract，共用生效時間查詢 | 先於 2026-12-01 00:00:00 +08:00 新增，保持 fee_id、request_hash 等參數，只改成 2026-11-30 15:59:59.999999Z。原先未拋錯 → 拒絕且提交後唯一原列全欄相同 | 合成契約 |
| 雙連線 | test_early_replay_waits_for_committing_writer，業務鍵鎖後查核 | pg_blocking_pids 與 pg_locks 確認等待，首筆提交後原先未拋錯 → 第二連線拒絕，原列不變且仍可合法重播 | 同一資料庫 |
| 臨界、等值時區與延遲重試 | test_boundary_and_delayed_replays_preserve_original，相符重播 | 兩版均通過。當刻、等值 UTC、後一微秒及數日後換 ID 與證據均回原列，保留原時間與證據 | 無外部排程 |
| 租戶與衝突 | 同上及既有 test_genuine_conflicts_and_tenant_isolation、test_history_and_conflicts_after_next_version | 兩版均通過。同鍵分租戶各一列，變更金額或版本仍優先報衝突 | app_role 的 RLS |
| 儲存庫與候選 | 修後執行 python3 scripts/validate_repository.py、python3 -m py_compile（上述實作及測試）、git diff --check | 各退出 0，修後 hosted validate、db-migration-lifecycle 亦通過 | 本紀錄為後續文件提交，最終同版 CI 與 Antigravity2 獨審由 PR 及候選流程另記 |
