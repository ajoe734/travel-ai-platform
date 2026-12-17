# 期間成本摘要的金額尺度（FV1-BILLING-DEV-6）

基線為 dev `3c059cbb3ec4101b1430caccba2b739afa6dc581`，含 `767e94bbb7972928d27183bc7b11a86bb0dd6d1b`。
母卡 FV1-BILLING 在期間成本報表接回 [cost_summary_by_outcome](../../../db/repository/billing_repository.py)。
`by_outcome` 每列新增 `currency_scale_ref`，分組、排序和下游查表鍵均為
`(outcome, cost_status, currency, currency_scale_ref)`。依 [0013](../../../db/migrations/0013_billing_settlement_cost.up.sql)
保留原始尺度識別，不換算、不跨尺度加總。案件數仍按案件計算。未變更計費來源、寫入流程或母卡驗收。

## PostgreSQL 16 驗證

兩次 push 均由 Repository validation 在隔離資料庫以正式 migration 執行 `pytest tests/db -v`。
[新反例](../../../tests/db/full_v1_billing/test_cost_summary_scale.py) 在兩版相同。透過 StoreSession 與
`record_operational_cost` 寫入兩個新租戶的合成 SUCCEEDED、ACTUAL、MODEL 明細，全部發生在
2026-11-28 00:00 UTC，截止為 2027-01-01 00:00 UTC（不含）。
因無更早成本，`read_reconciliation_rows` 的截止快照與摘要期間相同。
僅將成本交給 [reconcile](../../../services/billing/reconciliation.py)，逐組對比 AI_COST 金額與來源 ID 數。

- [反例版](https://github.com/ajoe734/travel-ai-platform/actions/runs/50123295928/job/154550894478)
  `48ca854c5ac2bcc24edbb5fbdd589d4c14d54804`，退出 1，320 通過、1 失敗、0 略過。
- [修正版](https://github.com/ajoe734/travel-ai-platform/actions/runs/50123582835/job/154551892311)
  `02e29f0ef6e697aad5b88a5a1a6403c6f260f8ca`，退出 0，321 通過（含指定帳務 26 項）、0 失敗、0 略過。

| 驗收情境 | 原始碼與檢查位置 | 反例版 → 修正版 | 限制 |
| --- | --- | --- | --- |
| 同幣別跨尺度 | cost_summary_by_outcome 的 SELECT、GROUP BY、ORDER BY 與列映射，test_cost_summary_separates_scales_and_tenants | 北店 TWD 一列 23（3 筆）→ scale-0 為 11（1 筆），scale-2 為 12（7 + 5，共 2 筆），成功仍為 1 案 | 合成尺度 |
| 對帳與隔離 | 同例逐組核對 groups 及 source_ids | 舊版在北店列比對失敗，未走完對帳 → 兩店各組一致，南店同鍵 scale-2 單列 99（1 筆） | 只比同期間同類明細 |
| 缺件與補正 | [test_cost_summary_cutoff](../../../tests/db/full_v1_billing/test_cost_summary_cutoff.py) 的 _check 與跨租戶補正 | 兩版通過，修正版另核對尺度。截止當下及之後保留 NULL 金額、幣別與尺度，截止前補正只計一次 7，成功 1 案 | 依 occurred_at |
| 自動成功與多幣別 | [test_billing_settlement_cost](../../../tests/db/test_billing_settlement_cost.py) 的 prior_human、later_period_human、manual_success、late_final_usage | 兩版通過，先前與當期人工介入排除，未來介入不回溯。修正版按完整鍵核對 TWD、JPY | 僅成本報表 |

本機系統 Python 缺 pytest，改用安裝 db/requirements.txt 的暫存 venv。
`python -m pytest -q tests/db/full_v1_billing tests/db/test_billing_settlement_cost.py` 退出 0，
未設定資料庫，26 項全略過。本機 `python -m pytest -q tests/full_v1/billing/test_reconciliation.py`
退出 0，8 通過。`python3 scripts/validate_repository.py` 退出 0。含本文件的候選 SHA 與 CI 見 PR 和交接紀錄。
未操作真實供應商、正式帳務或部署。
