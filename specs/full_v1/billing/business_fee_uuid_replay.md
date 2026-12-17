# FV1-BILLING-DEV-9 業務費租戶鎖鍵與契約版本 UUID 正規化 v1

原卡 `FV1-BILLING` 保留原交付與外部驗收；本卡僅補齊可獨立驗證的開發修正，不改原卡或其候選，接回位置為 `tenant_transaction` 內呼叫的 [billing_repository.record_business_fee](../../../db/repository/billing_repository.py#L82-L125)。

## 問題與呼叫端核對

以 `37bb91a8d6f8f4598e7357e4392aae9f81f963d5`（`FV1-BILLING-DEV-8`）為核對基準，[0013](../../../db/migrations/0013_billing_settlement_cost.up.sql) 的 `business_fee_charge` 以 PostgreSQL `uuid` 保存 `tenant_id` 與 `contract_version_id`，並由 `UNIQUE (tenant_id, operation, business_key)` 與 `RLS` 保護租戶隔離。舊版 `record_business_fee` 直接以呼叫端傳入字串計算 advisory lock（`f"{tenant_id}:business-fee:{business_key}"`），且於重播比對時比較 `str(result["contract_version_id"]) == contract_version_id`，導致：

1. 同租戶、同 `business_key` 但傳入等價 UUID 文字表示（大寫、去連字號或 `{...}`）時，重播比對誤判為不同契約而拋出 `IdempotencyConflict`。
2. 兩條連線以不同合法 `tenant_id` UUID 表示同時寫入同一 `(tenant_id, 'ENTERPRISE_USAGE_FEE', business_key)` 時，落入不同的 advisory lock key，在並發寫入時直接撞上 `business_fee_charge_tenant_id_operation_business_key_key` 而拋出 `UniqueViolation`。

全庫搜尋 `record_business_fee` 之呼叫端，僅見 [test_billing_settlement_cost.py](../../../tests/db/test_billing_settlement_cost.py)、[test_business_fee_replay_and_reversal.py](../../../tests/db/full_v1_billing/test_business_fee_replay_and_reversal.py)、[test_contract_effective_boundary.py](../../../tests/db/full_v1_billing/test_contract_effective_boundary.py) 與本卡新增的 [test_business_fee_uuid_replay.py](../../../tests/db/full_v1_billing/test_business_fee_uuid_replay.py)（另 [full_v1 seed](../../../db/seeds/full_v1/__init__.py) 直接寫入測試資料表）；目前尚無正式 service 層呼叫端。

## 設計變更

於 [billing_repository.py](../../../db/repository/billing_repository.py#L82-L125) 的 `record_business_fee` 入口直接替換原始字串鎖鍵與契約版本比對，不設雙讀或備用路徑：

1. 沿用 `record_settlement_entry`／`record_settlement_reversal` 已採用的資料庫 UUID 正規化語意，在 `_lock_keys` 之前執行 `SELECT %s::uuid::text, %s::uuid::text` 將 `tenant_id` 與 `contract_version_id` 正規化為 PostgreSQL 標準小寫連字號文字。
2. `_lock_keys(conn, f"{tenant_id}:business-fee:{business_key}")` 與後續查詢／寫入共用正規化後之 `tenant_id` 與 `contract_version_id`。
3. 重播比對保留原有全部欄位檢查（`contract_version_id`、`request_hash`、`usage_kind`、`usage_quantity`、`unit`、`amount_minor_units`、`currency`、`currency_scale_ref`），直接比對 `result["contract_version_id"]`（已由 `rows.row_as_dict` 正規化為字串），以及既有的 `c.effective_at <= usage.occurred_at` 與跨租戶隔離邊界。

## 驗收對應與實跑證據（§0.7）

本機在隔離暫存目錄與私有 Unix socket 啟動 PostgreSQL 16.2（`app_role` 連線、`psycopg 3.2.3`、`pytest 8.3.4`），使用合成契約與合成租戶資料進行基線紅燈重現與修正版驗證：

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版 `37bb91a` 重現 → 修正版 `a532979` 結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| 等價租戶與契約 UUID 的同鍵重播回傳同一筆業務費 | `db/repository/billing_repository.py:record_business_fee`、`tests/db/full_v1_billing/test_business_fee_uuid_replay.py::test_replay_with_equivalent_uuid_representations` | 基線：`IdempotencyConflict: business fee key was replayed with different contract or charge content`；修正版：6 種等價 UUID 表示均回傳同一筆業務費，明細僅 1 筆（probe 驗證 `first_id == replay_id == 3c8274ac-e961-48df-b3ab-9592e60ec38d`，`tenant_a_row_count = 1`） | `/tmp/fv1-billing6-env/bin/python -m pytest -v tests/db/full_v1_billing/test_business_fee_uuid_replay.py`；基線退出 1（6 failed, 1 passed）、修正版退出 0（7 passed, 0 failed, 0 skipped） | 本機隔離 PG 16.2 + 合成資料；hosted CI 待候選推送後追蹤 |
| 雙連線競爭同一業務鍵只建立一筆且無唯一鍵例外 | `db/repository/billing_repository.py:record_business_fee`、`tests/db/full_v1_billing/test_business_fee_uuid_replay.py::test_concurrent_same_key_with_equivalent_tenant_uuid` 與 `test_concurrent_conflict_raises_idempotency_conflict` | 基線：`rollback=False` 拋出 `psycopg.errors.UniqueViolation: duplicate key value violates unique constraint "business_fee_charge_tenant_id_operation_business_key_key"`，`rollback=True` 因未等待 advisory lock 而 `AssertionError`；修正版：`pg_locks` 觀測 `locktype='advisory' AND NOT granted` 確實阻擋，無 `UniqueViolation`，提交時重播回原筆、回滾時第二筆建立唯一 1 筆、改金額則拋 `IdempotencyConflict` | 同上 pytest（含 `compact`/`upper` × `rollback=False/True` 及並發衝突共 5 個案例），修正版全數通過（退出 0，7 passed, 0 failed, 0 skipped） | 同上；實際服務併發排程由母卡接回端驗證 |
| 真正不同契約或計價內容仍判定衝突並保持租戶隔離 | `db/repository/billing_repository.py:record_business_fee`、`tests/db/full_v1_billing/test_business_fee_uuid_replay.py::test_genuine_conflicts_and_tenant_isolation` | 基線與修正版均通過：換版本 `v2`、改 `request_hash`、`usage_kind`、`usage_quantity`、`unit`、`amount_minor_units`、`currency_scale_ref` 均拋 `IdempotencyConflict`；跨租戶共用鍵各自獨立 1 筆；帶入他租戶契約對已存在鍵拋 `IdempotencyConflict`、對未建鍵拋 `RepositoryError: business fee contract version unavailable at occurrence time` | 同上 pytest 與 inline probe（`conflict_err: IdempotencyConflict`、`foreign_err: RepositoryError`），退出 0 | 同上；合成資料不代替正式工作結果 |
| 既有結算沖回及契約生效時點回歸通過 | `tests/db/full_v1_billing/`、`tests/db/test_billing_settlement_cost.py`、`tests/db/test_cross_tenant_reference.py`、`tests/db/test_tenant_isolation.py` | 全數通過（涵蓋 `test_contract_effective_boundary.py`、`test_business_fee_replay_and_reversal.py`、`test_reversal_uuid_locking.py`、`test_reversal_occurrence_boundary.py`、`test_export.py`、`test_cost_summary_*.py` 等共 48 個測試） | `/tmp/fv1-billing6-env/bin/python -m pytest -v tests/db/full_v1_billing tests/db/test_billing_settlement_cost.py tests/db/test_cross_tenant_reference.py tests/db/test_tenant_isolation.py`；退出 0（48 passed, 0 failed, 0 skipped，另有 2 則既有 `jsonschema.RefResolver` 棄用警告） | 同上；未執行真實供應商、真實帳務或線上部署 |

## 靜態檢查

- `python3 -m py_compile db/repository/billing_repository.py tests/db/full_v1_billing/test_business_fee_uuid_replay.py` → 退出 0。
- `python3 scripts/validate_repository.py` → 退出 0（Original files verified: 12, Local documentation links checked: 560, JavaScript scripts checked: 5）。
- `python3 scripts/check_secret_hygiene.py` → 退出 0（`secret hygiene passed`）。

獨立審查交由 `Codex` 依同一候選 SHA 核對；hosted PostgreSQL CI 與合併由候選流程分開追蹤。
