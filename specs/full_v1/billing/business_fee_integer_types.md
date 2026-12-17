# FV1-BILLING-DEV-14 業務費整數型別驗證 v1

母卡 `FV1-BILLING` 保留原候選與正式執行驗收。接回點為 `tenant_transaction` 內的 [record_business_fee](../../../db/repository/billing_repository.py)。基線 `bf0d01a08e08e459664761f87a1c0bf4da00ba27` 包含指定的 `ea32a8cd778afe147bc453bb1f6718f1105a7651`。

## 契約與修正邊界

[ENG-12](../../billing/README.md) 與 [migration 0013](../../../db/migrations/0013_billing_settlement_cost.up.sql) 規定 `business_fee_charge.usage_quantity` 為正 bigint，`amount_minor_units` 為非負 bigint。兩者的 Python 參數均標註為 `int`。以 `git grep -l record_business_fee -- '*.py'` 核對，原呼叫端只有 `tests/db/test_billing_settlement_cost.py`、`tests/db/full_v1_billing/` 下的 `test_business_fee_replay_and_reversal.py`、`test_business_fee_uuid_replay.py` 與 `test_contract_effective_boundary.py`。[合成種子](../../../db/seeds/full_v1/__init__.py) 直接寫表，沒有正式服務呼叫端可代為驗證。

舊版以 tuple 比對重播內容，Python 將布林值與 0、1 視為相等。現於 UUID 正規化、取得鎖及查詢前，兩欄共用 `type(value) is int` 判定，不轉型。參照同模組 `record_settlement_entry` 的參數錯誤慣例，以含欄名的 `ValueError` 拒絕非整數。合法整數的範圍限制仍由原 SQL 負責。內容衝突仍為 `IdempotencyConflict`，新增時契約不可用仍為 `RepositoryError`。租戶 RLS、契約外鍵、業務鍵及計價方式均未變動。

## 可重跑證據

兩次均由 [Repository validation](../../../.github/workflows/repository-validation.yml) 的 `db-repository-tests` 執行 `pytest tests/db -v`。使用隔離 PostgreSQL 16、正式 migrations、合成租戶與契約，經 app_role 權限呼叫正式 repository。以下 A、B 使用相同的[回歸測試](../../../tests/db/full_v1_billing/test_business_fee_integer_types.py)，僅 repository 實作不同。

- A [只新增測試的舊版 ca12f3a35037c8cc668702915dc8c2678d61ed5b](https://github.com/ajoe734/travel-ai-platform/actions/runs/50172321725/job/154723325659) 退出 1，531 通過、20 失敗、0 略過。
- B [修正版 c53d5f634d9dc10fd09da6bf9cff2082a83beade](https://github.com/ajoe734/travel-ai-platform/actions/runs/50172615878/job/154724353179) 退出 0，551 通過、0 失敗、0 略過，9 則警告。下列項目有重疊，不重複加總。

| 驗收項 | 依據與修改位置 | A → B | 命令與證據 | 限制 |
| --- | --- | --- | --- | --- |
| 同鍵、同 request_hash，逐欄以 True 取代 1 | record_business_fee 入口與 test_reject_non_integer_without_changing_charges | 兩個 replay-True 案例均 DID NOT RAISE → 均依欄位拋 ValueError，0 元改 False 亦拒絕 | A、B 的 pytest 日誌，搜尋 replay-True 與 replay-False | 合成契約 |
| 新增及重播不改帳 | 同測試在同一交易比對租戶完整費用列 | 新增布林原為 PostgreSQL DatatypeMismatch → True、False、浮點、Decimal、字串共 20 案通過，拒絕後仍可查詢，新增維持零列，重播維持原列 | A、B 的 test_business_fee_integer_types.py | 僅業務費 |
| 合法整數、UUID 與生效時間 | 重播拒絕後換 fee_id 以合法整數重送，另跑 test_business_fee_uuid_replay.py、test_contract_effective_boundary.py | B 取得相同原列，含零金額。既有 UUID 7 案、生效邊界 6 案在 A、B 均通過 | A、B 的上述檔名 | 無正式費率驗證 |
| 雙連線、租戶隔離與帳務回歸 | UUID 套件的並發提交、回滾、衝突與租戶測試，另含跨租戶及 RLS 測試 | A 既有 97 案通過 → B 共 117 案通過，0 失敗、0 略過 | A、B 篩選 tests/db 下 full_v1_billing/、test_billing_settlement_cost.py、test_cross_tenant_reference.py、test_tenant_isolation.py | 未做線上負載測試 |

最後僅補本證據文件。交審 SHA 與同版 CI 由 PR 和 candidate lifecycle 記錄，交 Antigravity2 獨審。未執行真實供應商操作、正式帳務或部署，母卡仍須核對正式執行結果。
