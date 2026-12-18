# FV1-AFTERCARE-DEV-3 退款首次同鍵並發

2026-12-17，基線 dev `d365840b9d5b70fa016c497f9f358cf19e091bc9`。原生整合後由 FV1-AFTERCARE 接回退款預留與原途徑查核。母卡的正式跨渠道驗證、人工裁量與外部驗收仍待辦。本卡只使用隔離資料庫與合成付款，沒有呼叫金流、發送通知或變更母卡候選。

## 契約與鎖順序

依 [SD §5.2](../../../docs/sd/credit-and-refund.md) 與 migration 0004 的 `UNIQUE (tenant_id, operation, business_key)`，在 `db/repository/refund_repository.py` 的 `reserve_refund` 先以固定操作 refund、正規化租戶 UUID 和完整業務鍵取得交易級 advisory lock。付款 ID 不參與鎖鍵，避免同鍵換付款繞過比對。雜湊碰撞只會多等候，查詢仍比對原鍵和租戶。

原本 `FOR UPDATE` 鎖不到尚未可見的退款。沿用 `db.repository.db.tenant_transaction` 的短交易，在 PostgreSQL 預設 READ COMMITTED 以獨立下一句查退款，首筆提交後可讀到原列，回滾後可重新預留。已存在時只鎖退款列並比對內容，忽略新提議的 refund_id。無列時才以既有條件 UPDATE 鎖付款，檢查租戶、幣別、正金額與可退額，再新增退款。成功與釋放仍先更新退款再更新付款。未改交易邊界、唯一約束或例外傳遞。此驗證未涵蓋更高隔離級別。

## 重現與驗收

Repository validation 的 db-repository-tests 執行 `pytest tests/db -v`，採 PostgreSQL 16、正式 migrations 與 app_role。新檔 `tests/db/full_v1_aftercare/test_refund_same_key_concurrency.py` 的 `_race` 等到 pg_blocking_pids 確認第二個 backend 被首筆阻擋才釋放交易。兩筆呼叫正式 reserve_refund，各提議不同退款 ID。`_check` 核對付款的已收、已退、預留三個計數及退款完整列集合。

[原版測試 bc784b306fde5c184e98e14349a20729224149d3](https://github.com/ajoe734/travel-ai-platform/actions/runs/50078375364/job/154392093612) 僅加重現測試，退出 1，174 過、2 敗、0 略過。

[修正版 ea61f75a61c9363e48c743765d4cb720a96b10e4](https://github.com/ajoe734/travel-ai-platform/actions/runs/50078646249/job/154393036563) 同命令退出 0，183 過、0 敗、0 略過，含下列 17 例。validate 與 db-migration-lifecycle 皆通過。

| 觸發情境與測試 | 原版 | 修正版實跑結果 |
| --- | --- | --- |
| 同鍵 70 × 2，test_first_same_key_replays_once | InsufficientRefundBalance | 同一退款 ID，僅一列 RESERVED，計數 (100, 0, 70) |
| 同鍵 30 × 2，同上 | UniqueViolation，refund_tenant_id_operation_business_key_key | 同一退款 ID，僅一列 RESERVED，計數 (100, 0, 30) |
| test_first_same_key_conflict_does_not_reserve_again，付款、金額、幣別、精度或補救關聯各變一項 | 新增防回歸，未在原版跑 | 5 例均為 IdempotencyConflict。捕捉後提交，原付款仍只預留 70，另筆 (100, 0, 0) 且無退款列 |
| test_waiter_reserves_after_first_rollback | 新增防回歸 | 首筆 70 回滾，等待者 30 成為唯一預留，重播回同一列 |
| test_same_key_other_tenant_commits_before_first | 新增防回歸 | 租戶 B 先提交，A、B 各一列，分別只預留 70、30 |
| test_refund_concurrency.py 不同鍵與超額 | 2 過 | 2 過，兩筆 60 僅一筆成功，51 超過 50 時預留仍為零 |
| test_refund_reconciliation_concurrency.py 查核與回執重播 | 4 過 | 4 過，PENDING、UNKNOWN 都保留 70，成功後已退 70，另一鍵 30 可預留、40 遭拒 |
| test_credit_remedy.py 原收款路徑與 UNKNOWN | 2 過 | 2 過，submit_refund_to_original_collector 限原途徑，未知結果保留額度 |

最終文件提交後的完整 SHA、同候選 push 工作與 PR 檢查由 FV1-AFTERCARE-DEV-3 handoff 與 GitHub bus 對照。Antigravity2 獨審及整合紀錄另由候選流程寫入。
