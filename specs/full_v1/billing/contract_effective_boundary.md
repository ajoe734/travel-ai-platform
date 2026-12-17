# FV1-BILLING-DEV-4 業務費生效邊界

依 [SA FR-26](../../../docs/sa/sa-v1.0.md)、[ENG-12](../../billing/README.md) 與
[0013](../../../db/migrations/0013_billing_settlement_cost.up.sql)，核對基準
`72fc4ea1`、#30（重播與沖回）、#51（分幣別對帳）、#71（成員匯出）。
工作基線 `ffd07e4640bd2d5fb478b51619c0bcdca3d56365` 的 0013 與計費 repository 和指定基準一致。

## 新增與重播

[record_business_fee](../../../db/repository/billing_repository.py) 在 tenant_transaction 內沿用原業務鍵鎖。
既有列先比對版本、request hash、用量種類與數量、單位、金額、幣別及尺度。相符回原列，
不同拋出 IdempotencyConflict。後續版本不改變這項判斷。

0013 的 RLS、不可變觸發器與租戶／版本／幣別外鍵未檢查生效時間。新列改用單一
INSERT SELECT，依同租戶的指定版本比對 `effective_at <= occurred_at`。
兩者以 PostgreSQL timestamptz 比較，寫入同一個業務時間。找不到、跨租戶或尚未生效時
統一拋出 RepositoryError，不占用業務鍵。幣別仍交由原外鍵檢查。
契約未定義終止日或自動取最新版，故不以新版生效時間截斷前版。

## FV1-BILLING 接回位置

基線全庫搜尋 `record_business_fee`，呼叫僅見 tests/db/test_billing_settlement_cost.py
與 tests/db/full_v1_billing/test_business_fee_replay_and_reversal.py。另有 db/seeds/full_v1
合成資料及 schema 測試直接寫表，無正式工作結果呼叫端。此防護限 repository 入口。
母卡仍須由正式工作結果提供可信租戶、契約版本、業務發生時間、穩定鍵與依約核定的費用，
在 tenant_transaction 呼叫此入口。未代行正式費率核定、外部驗收或上線。

## PostgreSQL 16 驗證紀錄

兩次 hosted Repository validation 均以正式 migration、app_role 和合成契約執行
`pytest tests/db -v`。同一份[邊界測試](../../../tests/db/full_v1_billing/test_contract_effective_boundary.py)
在交易提交後另開交易，核對可見明細的租戶、鍵、費用 ID、版本、時間及金額。

- [舊實作加測試 80459c68783e874e5dce95123f7fb512cdbb57b8](https://github.com/ajoe734/travel-ai-platform/actions/runs/50109321454/job/154501714215) 退出 1，244 通過、3 失敗。
- [修正版 77da6a76fef79e81c0ceb77ecda7a3e6a5717b2f](https://github.com/ajoe734/travel-ai-platform/actions/runs/50109457143/job/154502199171) 退出 0，247 通過。兩輪各有 9 項警告，無跳過。後續僅補本紀錄，候選 CI 依 PR head 另核對。

| 驗收與測試 | 舊實作 | 修正版 |
| --- | --- | --- |
| 生效前 1 微秒，test_before_effective_at_does_not_reserve_key | 新增成功，未拋錯 | 拒絕後零列，同鍵當刻可新增一列 |
| 當刻及後 1 微秒，test_effective_instant_inclusive | 三例通過 | +08:00 與 Z 表示同一瞬間，後 1 微秒亦按原時間入帳 |
| 歷史重播，test_history_and_conflicts_after_next_version | 重播及衝突通過，第二版提前新增未拋錯 | 重播回原列，換版本或改金額均衝突，提前新增遭拒，僅保留兩版各一筆合法費用 |
| 租戶及版本，test_foreign_or_unknown_version_has_no_effect | 外租戶由外鍵拒絕，例外型別不符，未走到未知版本 | 兩者均由入口拒絕，兩租戶零列 |
| #30 跨期沖回與 #51、#71 對帳匯出 | 原回歸通過 | full_v1_billing 下 test_business_fee_replay_and_reversal.py 與 test_export.py 全通過，含跨期餘額、TWD／JPY 分店讀取與授權撤回 |
