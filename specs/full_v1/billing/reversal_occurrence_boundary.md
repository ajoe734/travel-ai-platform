# FV1-BILLING-DEV-7 沖回發生時間邊界 v1

查證基準 `7ed69d57568274861b685e78716a334cb814698b`，同步 dev
`3786b9894e772d5e241b6e479165666016717afe`。母卡 FV1-BILLING 在退款成功後的結算寫入接回
[billing_repository.record_settlement_reversal](../../../db/repository/billing_repository.py)，
再由[授權明細與匯出](../../../services/billing/export.py)查核。現有直接呼叫在
`tests/db/test_billing_settlement_cost.py` 與 `tests/db/full_v1_billing/test_business_fee_replay_and_reversal.py`。
另一寫入函式 record_settlement_entry 只接受正額原列。母卡候選、正式工作結果及外部驗收維持原流程。

[0013](../../../db/migrations/0013_billing_settlement_cost.up.sql) 的 settlement_entry
使用 timestamptz，複合外鍵、正負號、唯一索引及不可變觸發器均未限制兩列先後。
[0014](../../../db/migrations/0014_full_v1.up.sql) 增加據點存取限制，未補時序。
沿用業務鍵與原列的 advisory lock、成功退款配對、業務鍵及退款組合重播判定。
僅新增時在原累計金額查詢一併比較兩個 timestamptz，早於原列即拋 RepositoryError。
因此當沖回時間小於排他截止點時，原列也必定小於截止點。未改讀取、回填歷史或限制直接 SQL。

## 驗收證據

[同一組測試](../../../tests/db/full_v1_billing/test_reversal_occurrence_boundary.py) 使用 StoreSession、
app_role、合成付款及成功退款，沿用 _sale、_refund、_reverse。GitHub Actions 隔離 PostgreSQL 16
執行 `pytest tests/db -v`，計費範圍含 full_v1_billing 與 test_billing_settlement_cost.py。

- 舊版 `badbbadf2fafa8e8b9631db91f450a52ea962f53` 只加測試。
  [PG 紀錄](https://github.com/ajoe734/travel-ai-platform/actions/runs/50133462539/job/154586666080)
  退出 1，325 通過、2 失敗、0 略過。兩個失敗均在正式對帳時發生。
- 修正版 `285eb95676e55c6defd2fb1f80d4a2d8b9c295f7`。
  [PG 紀錄](https://github.com/ajoe734/travel-ai-platform/actions/runs/50133766695/job/154587719603)
  退出 0，327 通過（計費 31）、0 略過。
  [一般檢查](https://github.com/ajoe734/travel-ai-platform/actions/runs/50133766695/job/154587720193)
  含 `python3 -m pytest tests --ignore=tests/db -v` 退出 0，1314 通過（計費 11）、0 略過。
  migration lifecycle 通過。VM 缺 pytest，本機單檔 pytest 退出 1，未執行案例，以上結果來自 hosted CI。

| 驗收情境 | 實作與測試 | 舊版 → 修正版 | 限制 |
|---|---|---|---|
| 2026-11-28 00:00 UTC 前一微秒沖回 40，截止為原入帳時刻 | record_settlement_reversal、test_before_sale_rejected 的 read_details 與 export_json | 寫入後兩入口均拋 ValueError（invalid reversal pair）→ 拒絕新增，當下為空，延長截止只見原列 100 與既有據點資料 | 僅驗新增 |
| 同瞬間 UTC、前一天 19:00 −05:00、晚一微秒 | test_reversal_chain_at_cutoffs、_snapshot | 兩版均通過。等時在下一微秒同見兩列，晚一微秒時先見原列，再見淨額 60 | 時間以 UTC 比對 |
| 跨期、重播、超額 | 同案重送 40，12 月 2 日嘗試 61 再沖回 60 | 兩版均回原 ID、拒絕 61，跨期截止淨額 60，延長一微秒歸零 | 合成退款 |
| 兩租戶同鍵 | 同案切店並核對兩入口的列 ID、原列與退款關聯、金額 | 兩版均拒絕引用他店原列，另一店保留淨額 60 | 無真實金流 |
| 最終文件提交 | 同版 PR 的 Repository validation 與 Antigravity2 獨審 | 依候選交接及 GitHub bus 記錄 | 不代行合併及外部驗收 |
