# FV1-BILLING-DEV-17 原始結算指定版本的生效邊界

基線 `ca3bce4ea3d67e988eb32c6c2d36989e75db33f4` 含指定的 `f1870db5`。
依 [SA 的 SettlementEntry](../../../docs/sa/sa-v1.0.md) 與 [ENG-12](../../billing/README.md)，
原始結算沿用已保存的訂單歸因。[0013](../../../db/migrations/0013_billing_settlement_cost.up.sql)
允許空版本，指定版本時以複合外鍵核對租戶、版本及幣別。契約快照與結算列均不可變。
[0014](../../../db/migrations/0014_full_v1.up.sql) 的 `fv1_store_guard` 限制分店存取。
兩者都未比較發生與生效時間。

## 入口與適用範圍

[record_settlement_entry](../../../db/repository/billing_repository.py) 沿用 UUID 正規化與
`(tenant_id, business_key)` 交易鎖。既有列先比對訂單、版本、歸因、項目、金額、幣別、
尺度和 PostgreSQL JSONB 計價依據。不同即拋出 `IdempotencyConflict`。
新增和相符重播指定版本時，共用同租戶、同版本的 `effective_at <= occurred_at` 查詢。
PostgreSQL 將輸入轉成 `timestamptz`，新增寫入該查詢回傳的時刻。尚未生效、版本不存在
或租戶不符均拋出 `RepositoryError`。合法重播回原列，發生時間不加入業務鍵。
空版本不查契約，新版本不截斷舊版本，沖回仍由 `record_settlement_reversal` 引用原列。

基線全庫搜尋此函式，僅 `tests/db/test_billing_settlement_cost.py` 指定版本，發生時間等於生效時間，
含異幣別外鍵拒絕案例。`tests/db/full_v1_billing/` 下的 attribution_uuid_replay、
business_fee_replay_and_reversal、export、reversal_uuid_locking、settlement_basis_replay、
settlement_integer_types 測試均傳空版本，既有呼叫無需修改。此檢查限 repository 入口。
合併後由 FV1-BILLING 在正式工作結果入帳處接回，以可信租戶、已歸因訂單、穩定鍵、
發生時間及依約核定的金額與依據在 `tenant_transaction` 呼叫。未推定費率、修改母卡候選、
執行外部交易或部署。

## PostgreSQL 16 驗證

兩輪 hosted Repository validation 均執行 `pytest tests/db -v`，由 tests/db/conftest.py
套用正式遷移，以獲授 app_role 的測試帳號執行[同一組案例](../../../tests/db/full_v1_billing/test_settlement_effective_boundary.py)。
T 為 2026-12-01 00:00:00 +08:00，等同 2026-11-30 16:00:00 UTC。

- [修前 de9dd0d47c54b1e5b404df451c9198ef7fd3d1ab](https://github.com/ajoe734/travel-ai-platform/actions/runs/50183362052/job/154761784717) 退出 1，600 通過、3 失敗。
- [修後 ad2733f44e87d6b5f7ecb7aa8f2bf5fa82789588](https://github.com/ajoe734/travel-ai-platform/actions/runs/50183628810/job/154762696389) 退出 0，603 通過，含 142 項帳務測試。兩輪各 9 警告，無跳過。

| 驗收項 | 正式入口與案例 | 修前 → 修後 | 限制 |
| --- | --- | --- | --- |
| 提前新增 | test_early_insert_leaves_key_free | T−1 微秒未拋錯 → 拒絕且提交後零列，同鍵在 T 可入帳 | 合成訂單 |
| 提前重播與衝突順序 | test_early_replay_checks_content_first | T 的原列以 T−1 微秒及等值 JSONB 重播未拋錯 → 拒絕且原列保留。兩版均先拒絕改版本、數字改布林 | 比對已提交的 ID、版本、鍵、時間、金額與依據 |
| 歷史版本與時區 | test_historical_version_and_replay | 兩版均可在 T、T＋1 微秒新增第一版，第二版於 T＋1 微秒生效。UTC 與 +08:00 重播保留一列及原時刻 | 無終止日規則 |
| 版本隔離 | test_foreign_and_missing_versions | 外租戶觸發外鍵錯誤，未執行未知版本 → 兩者皆由入口拒絕，兩租戶零列 | app_role 權限 |
| 空版本、JSONB、部分沖回 | test_settlement_basis_replay、test_partial_replay_limit_and_next_period_chain | 兩版均通過，保留相符重播、異質內容衝突、部分沖回上限與跨期鏈 | 合成退款 |
| 儲存庫與候選 | `python3 scripts/validate_repository.py`、`python3 -m py_compile db/repository/billing_repository.py tests/db/full_v1_billing/test_settlement_effective_boundary.py`、`git diff ca3bce4 --check` | 修後各退出 0，hosted validate 與 db-migration-lifecycle 通過 | 本紀錄另作文件提交，最終同 SHA 的 CI 與 Antigravity2 獨審由候選流程記錄 |
