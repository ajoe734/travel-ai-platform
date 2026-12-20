# FV1-BILLING-DEV-12 結算與沖回的計價依據重播

合併後由 FV1-BILLING 接回 [結算核對](reconciliation.md) 的原列與退款沖回驗收。
本次只處理計價依據的等價判定。正式工作結果歸因仍依母卡前置驗收，未改母卡候選或執行外部操作。

## 比較契約

[0013 migration](../../../db/migrations/0013_billing_settlement_cost.up.sql) 定義
`settlement_entry.basis jsonb NOT NULL`、租戶內業務鍵唯一及
`settlement_reversal_once_per_refund`。Python 的容器比較會把布林與 0、1 混同。
[billing_repository.py](../../../db/repository/billing_repository.py) 的
`_SETTLEMENT_REPLAY_SELECT` 在讀取原列時直接求值 `basis = %s::jsonb`，
與新增列使用同一份序列化輸入。比較結果不進入回傳欄位。以鍵找列時不過濾 basis，
讓內容不同的既有列仍能回報 `IdempotencyConflict`。

`record_settlement_entry` 保留訂單歸因、契約、種類、金額、幣別與精度檢查。
`record_settlement_reversal` 保留原列、退款、業務鍵與負金額核對，預查與衝突後
共用 `read_refund_reversal`。租戶範圍、交易鎖、累計上限與時間界線不變。

以 `git grep -nE 'record_settlement_(entry|reversal)' -- '*.py'` 盤點，既有呼叫端為
tests/db/test_billing_settlement_cost.py 與 full_v1_billing 下的 test_attribution_uuid_replay、
test_business_fee_replay_and_reversal、test_export、test_reversal_uuid_locking。
逐一檢查 repository 的 basis 引用，四處均已移除 Python 對原始 basis 的直接或 tuple 比較。

## 可重跑證據

基線 dev `21ca38cf82ca694cc3e933e4bc0cfe9af3223197` 加入[同一專項測試](../../../tests/db/full_v1_billing/test_settlement_basis_replay.py)
後為 `1fb2de87fc6a15ad3991e0a421d701f956c71f74`，實作修正為
`2bc235dd065a9c8c309d0cdd7cd26dd06dfce1d1`。Python 3.12.3、pytest 8.3.4、
psycopg 3.2.3、隔離 PostgreSQL 16.2，僅私有 Unix socket。tests/db/conftest.py
套用正式 migration，以 app_role 建立合成訂單、付款與成功退款。

`sale` 與 `reversal` 跨交易按業務鍵重播。`prior` 與 `conflict` 僅安排 SQL 執行時序，
分別在退款組合預查前或 INSERT 前於同交易重入正式沖回入口，讓先寫入者可見。
後者實際觸發 ON CONFLICT DO NOTHING。未模擬 SQL 結果，也不以此推論跨連線競爭。

| 驗收與位置 | 舊版 → 修正版 | 命令與限制 |
| --- | --- | --- |
| 四路徑的 rules[0].flags 內 true 改 1、false 改 0 | 8 例未拋例外 → 8 例均為 IdempotencyConflict | 第一行，逐次核對列 ID、鍵、basis 文字、關聯、金額與餘額，原列 1 筆餘 100，部分沖回後 2 筆餘 60 |
| 物件鍵重排且 1 改 1.0、陣列換序或增加 null | 兩版均 4 例回傳原列、8 例拒絕 | 第一行，舊版退出 1，12 通過、8 失敗、0 略過。修正版退出 0，20 通過、0 失敗、0 略過 |
| 部分退款、跨期沖回、UUID 鎖與租戶隔離 | 舊版只跑專項，修正版含專項共 94 通過、0 失敗、0 略過 | 第二行退出 0，既有 RefResolver 棄用警告 2 則。第三行退出 0 |
| 同版獨審與 CI | 文件提交後的 SHA 與重跑結果見候選交接 | 待 Antigravity2 與 hosted CI，未驗真實供應商或上線 |

```sh
python -m pytest -q tests/db/full_v1_billing/test_settlement_basis_replay.py
python -m pytest -q tests/db/full_v1_billing tests/db/test_billing_settlement_cost.py tests/db/test_cross_tenant_reference.py tests/db/test_tenant_isolation.py
python3 scripts/validate_repository.py
```
