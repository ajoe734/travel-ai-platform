# FV1-BILLING-DEV-2 對帳快照 v1

基線為含 #30 的 dev `ad966ea4831f9fb31f7808320ad3452cbe15d869`。沿用
[ENG-12](../../billing/README.md)、[0013](../../../db/migrations/0013_billing_settlement_cost.up.sql)
及 [billing_repository](../../../db/repository/billing_repository.py) 的原始列。未新增帳本或依賴。

## FV1-BILLING 接回位置

母卡在確認成員範圍、以 tenant_transaction 讀取獲授權的明細後，於費用明細及差異查核服務呼叫
[reconcile](../../../services/billing/reconciliation.py)。本函式不做授權、讀庫、退款狀態查核或外部 I/O。
傳入兩個可迭代的 mapping 集合，分別為 `_SETTLEMENT_COLUMNS`、`_COST_COLUMNS` 的 repository 回傳列。
使用 rows.row_as_dict 正規化後的字串識別、整數最小單位及原始 occurred_at。金額輸出為 Python 整數，
跨語言傳輸由呼叫端依 [Money](../../domain/common/money.schema.json) 轉十進位字串。

傳入截至查核時間的完整快照，包含跨期原列與調整列。回傳累計淨額，單期增量需由呼叫端另取兩次快照比較。
各集合獨立按 (tenant_id, id) 去重，逐欄一致才接受重播，同租戶 business_key 不可對應不同 id。
缺必要欄位、識別衝突或關聯不成立時拋出 ValueError，不回傳部分結果。來源識別按字串排序。

## 金額與缺件

- `report[tenant_id]["groups"][(currency, currency_scale_ref)]` 下各項分列
  `amount_minor_units` 與 `source_ids`。無跨組合計、匯率、費率或幣別推算。
- record_settlement_entry 的 GMV、PLATFORM_REVENUE、CHANNEL_COMMISSION、SUPPLIER_PAYABLE
  各自加總。渠道結算取佣金，平台收入只取已列帳的收入，避免再把 business_fee_charge 當收入加一次。
  record_settlement_reversal 已帶負號，reversals 保留原列及調整識別、兩個發生時間、退款識別與調整額。
  同租戶原列須為正，訂單、合約版本、歸因、項目、幣別及尺度相符。每原列每退款限一次，累計不得超額。
- 本版 AI_COST 取 MODEL。VOICE、MESSAGE、QUERY、HUMAN 各自列示，避免假定所有用量均為 AI。
  ACTUAL 與加上 _ESTIMATED 後綴的估值分列。沒有實際 MODEL 時 AI_COST 金額為 None，已知零仍為 0。
- record_operational_cost 的 INCOMPLETE 金額、幣別、尺度皆為空。租戶層 missing_count、missing_ids
  只列未補正缺件，不按幣別重複計數。只有缺件時 groups 為空。該租戶同類實際成本在各組均維持
  None，known_minor_units 保留已知小計。完全未收到的用量無從計數，須由母卡比對正式執行結果。
- 依 cost_summary_by_outcome 的排除語意，ACTUAL 透過 supersedes_cost_id 取代同租戶唯一 INCOMPLETE，
  保留 supersedes 的新舊 id 對照。沿用原業務鍵加 `:final`，案件、訂單、請求雜湊、類別、結果、
  人工補救、數量、單位及既有供應商用量識別須一致。非缺件列不可重用同租戶 provider_usage_ref。

## 驗收證據

本卡為新增能力，無前輪退修。反例版 `90b1b45` 尚無服務模組，載入失敗不算業務重現。
實作版 `257862bf05439b6c0cecb5de73f5142cb31f4889` 直接執行
[合成測試](../../../tests/full_v1/billing/test_reconciliation.py)，無 mock。候選完整 SHA 與重跑結果記於 handoff。

| 驗收項 | 實作與測試 | 實測結果 |
| --- | --- | --- |
| 四項來源 | _settlements、_costs / test_independent_sources | GMV 500、收入 50、佣金 100、模型 3 分列，應付 350 獨立 |
| 幣別、尺度及租戶 | _group / test_replay_and_cross_period_isolation、test_invalid_money | 第二租戶、USD、另一尺度均不變，拒絕非法金額 |
| 缺件與補正 | _costs / test_missing_then_corrected、test_invalid_finalization、test_estimate_unknown_and_actual_zero | 缺 1 件時已知 3，補 7 後為 10，另一租戶仍缺 1 件 |
| 重播與衝突 | _index / test_reject_conflicting_replays、test_replay_and_cross_period_isolation | 亂序重播一致，拒絕同識別異內容 |
| 跨期調整 | _settlements / test_reversal_boundaries、test_replay_and_cross_period_isolation | 11 月 100、12 月沖回 40 餘 60，再沖 60 歸零，拒絕 61 |

`python3 -m unittest discover -s tests/full_v1/billing -v` 退出 0，8 通過、0 失敗、0 略過。
`python3 scripts/validate_repository.py` 退出 0，靜態檢查通過。PG、成員授權、正式事件、供應商與部署未執行，
保留母卡驗收。此處不代表同版 CI、獨立審查或合併已通過。

## PR #51 共用 CI 失敗後複驗

[原 validate](https://github.com/ajoe734/travel-ai-platform/actions/runs/50057637937/job/154319884076)
與 [#57 定位紀錄](../../../support/unblock/FV1-BILLING-DEV-2/FV1-BILLING-DEV-2-UNBLOCK-MANUAL-UNBLOCK.md)
指出訂位測試的批准讀回問題。以下使用 pytest 8.3.4，舊版由 git archive 解出，新版合入含 #53 的 dev
`a6a7e83b65d56559692b30dce22cce63b6686d47`。對帳函式與測試均未改動。

| 觸發情境 | 依據與修正 | 舊版 → 合併版 | 命令與結果 | 限制 |
| --- | --- | --- | --- | --- |
| 批准後派送與 UNKNOWN 重播 | tests/full_v1/booking/test_quote_revision.py 的 booking 替身經 #53 store_approval 讀回同版 APPROVED，保留 dispatch_booking 的正式檢查 | `414e1c6bd1696cf699b21780a4e42f6dbe224733` 14 通過、6 失敗、0 略過 → `9668a7119408c85249fa9c5b80a5ab6801c66b24` 訂位與帳務 37 通過、0 失敗、0 略過 | 舊版 `python -m pytest tests/full_v1/booking/test_quote_revision.py -q --tb=line` 退出 1，合併版 `python -m pytest tests/full_v1/booking tests/full_v1/billing -q --tb=line` 退出 0 | 訂位儲存與供應商使用替身 |
| 上表五項與共用回歸 | 同一合併版，帳務直接呼叫 reconcile | 帳務 8 項全通過，非 DB 561 通過、0 失敗、0 略過、307 警告 | 前述 unittest、`python -m pytest tests --ignore=tests/db -q --tb=line`、`python3 scripts/validate_repository.py`、`git diff --check origin/dev` 均退出 0 | 最終文件版重跑結果見 handoff，PG 及外部驗收範圍同上 |
