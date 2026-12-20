# FV1-BILLING-DEV-15 結算與退款沖回的整數契約 v1

從 dev `05d577c9006185de3a4bc1ef5712538b3de87e81` 分出，包含指定基線 `188d29dc150c6d29f7a2ed9ae71913bad1d1a089`。母卡 `FV1-BILLING` 在 `tenant_transaction` 內接回 [billing_repository.py](../../../db/repository/billing_repository.py) 的兩個入口，保留母卡原候選與外部驗收。

## 金額與重播

[ENG-12](../../billing/README.md) 使用最小幣別單位。[migration 0013](../../../db/migrations/0013_billing_settlement_cost.up.sql) 的 `settlement_entry.amount_minor_units` 是非零 bigint，原列為正，退款沖回為負。呼叫 `record_settlement_entry` 和 `record_settlement_reversal` 時均傳正整數，沖回由 repository 套用負號。

兩入口與 `record_business_fee` 共用 `_require_integer`，只接受 `type(value) is int`，不做轉型。在查詢、鎖定、比對與取負之前，非整數一律拋出含 `amount_minor_units` 的 `ValueError`。零及負整數仍拒絕，沖回的正數檢查提前，因此同鍵非正數也先回報 `ValueError`。合法正整數同鍵異內容仍為 `IdempotencyConflict`。未改動 RLS、歸因、成功退款與原訂單關聯、退款唯一索引、累計上限或期間規則。

以 `git grep -lE 'record_settlement_(entry|reversal)' -- '*.py'` 核對基線，呼叫端只有 `tests/db/test_billing_settlement_cost.py` 和 `tests/db/full_v1_billing/` 的 attribution_uuid_replay、business_fee_replay_and_reversal、export、reversal_uuid_locking、settlement_basis_replay 測試，沒有上層服務代驗型別。

## PostgreSQL 驗證

[Repository validation](../../../.github/workflows/repository-validation.yml) 的 db-repository-tests 以 PostgreSQL 16、正式 migrations、app_role 與合成付款及退款執行 `pytest tests/db -v`。A、B 使用同一份[專項測試](../../../tests/db/full_v1_billing/test_settlement_integer_types.py)。

- A [68d517e4b5c21caf8dd91500f7c55b49772b0c03](https://github.com/ajoe734/travel-ai-platform/actions/runs/50175972526/job/154736072333) 僅加測試，退出 1，20 失敗、562 通過、0 略過。
- B [9e96d2c35112c136d69a8148727e16966b812e5a](https://github.com/ajoe734/travel-ai-platform/actions/runs/50176272776/job/154737097261) 修正入口，退出 0，582 通過、0 失敗、0 略過，9 則警告。

| 驗收項 | 依據與修改位置 | A → B | 日誌定位 | 限制 |
| --- | --- | --- | --- | --- |
| 金額一同鍵重播 | 原列 tuple 比較與沖回取負前檢查 | True、1.0 在兩入口皆 DID NOT RAISE → 四案均 ValueError，保留原 ID、筆數及餘額 | A、B 搜尋 True-replay、1.0-replay | 合成原列 +1、沖回 -1 |
| 新增與重播型別一致 | test_integer_boundary 經兩個正式入口 | 舊版新增 True 沖回、1.0 原列成功，True 原列為 DatatypeMismatch、1.0 沖回為 TypeError → 含 False、Decimal 與字串共 20 案通過 | A、B 的 test_settlement_integer_types.py | 僅檢查結算子帳 |
| 正整數與冪等衝突 | test_integer_boundary 拒絕後用 1、2 重播 | A 被型別斷言攔下 → B 用 1 取得原 ID、2 觸發衝突，帳本不變 | B 的 replay 案例 | 合成業務鍵 |
| 退款、異租戶與跨期 | test_cross_period_partial 及既有帳務測試 | A、B 均保留 11 月原列 3、12 月沖回 -1，超額與異租戶拒絕後餘額 2，另一租戶零列 | B 的 full_v1_billing/ 與 test_billing_settlement_cost.py 合計 134 案通過，含本專項 21 案 | 正式 schema，無外部金流 |

交審版另在同一矩陣逐次驗證零與負整數的正數限制及拒絕後帳本。以 PR head 的 Repository validation 和 Antigravity2 同版獨審為準，結果由 candidate lifecycle 收錄。未執行真實付款、退款、供應商驗收或上線。
