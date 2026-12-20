# FV1-BILLING-DEV-10 營運成本重播與用量補正 v1

母卡 `FV1-BILLING` 保留原交付與外部驗收。合併後由母卡在租戶交易內接回
[billing_repository.record_operational_cost](../../../db/repository/billing_repository.py)，核對正式工作結果與用量證據。本卡未改母卡候選。

## 身分與衝突邊界

[0013](../../../db/migrations/0013_billing_settlement_cost.up.sql) 的 `operational_cost_record`
以 UUID 保存租戶、案件及可空訂單。租戶內業務鍵唯一，非 INCOMPLETE 的提供者用量與每筆原始成本的補正各有唯一索引。
原實作以輸入文字組鎖鍵，並拿輸入文字和 [row_as_dict](../../../db/repository/rows.py) 回傳的標準 UUID 比較。

沿用 `record_business_fee` 的 PostgreSQL `::uuid::text`，在取得交易鎖前一次轉換
`tenant_id`、`case_id`、`order_id`，保留 SQL NULL。原鍵、`:final` 與提供者鎖共用標準租戶值。
訂單歸屬查詢、`_same_cost`、補正身分與寫入共用相同 UUID。維持 RLS、複合外鍵、數量的 Decimal 比較、
`business_key`、`request_hash`、`provider_usage_ref` 的逐字語意與原有內容檢查。未更動 schema 或呼叫介面。

以 `git grep -n 'record_operational_cost(' -- '*.py'` 核對直接呼叫端。基線只有
`tests/db/test_billing_settlement_cost.py` 及 `tests/db/full_v1_billing/` 下的
`test_cost_summary_cutoff.py`、`test_cost_summary_scale.py`、`test_export.py`，未見正式服務呼叫端。

## 重現與驗收

基線 dev `a864eb1d3470c2bca7ce19cf4dc9af56e99d997f` 包含指定的 `568b4fa`。
僅新增測試的 `53a507ba6b0e78dc4d06b187724ebb6a510e600b` 保留舊實作，
修正版為 `a3f05c681626bbb22c810e27a4f712f7d25f5d6b`。後續文件提交不改程式與測試。
隔離 PostgreSQL 16.2 僅使用私有 Unix socket，透過 tests/db/conftest.py 套用正式 migration，
以 app_role 及合成資料執行。使用 psycopg 3.2.3、pytest 8.3.4。

| 驗收與[測試位置](../../../tests/db/full_v1_billing/test_operational_cost_uuid_replay.py) | 舊版結果 | 修正版結果 |
| --- | --- | --- |
| `test_uuid_replay` 直接重播，案件或訂單大寫、去連字號，含無訂單 | 6 例誤拋 IdempotencyConflict | 6 例回傳完整原列，只有一筆 |
| 同測試 INCOMPLETE → ACTUAL | 6 例誤拒補正身分 | 6 例以標準及等價表示重播，同一筆 :final 指向原列，共兩列 |
| `test_conflicts_preserve_chain`、`test_no_order_case_conflict` | 2 例通過 | 2 例通過。不同案件、同案不同訂單、移除訂單、數量、雜湊、提供者、補正金額變更均拒絕，逐列快照不變。不同租戶可各用同一鍵及提供者識別 |
| `test_shared_lock` 兩條連線混用標準與大寫無連字號租戶 | 分別撞上業務鍵及提供者唯一索引，2 例 UniqueViolation | 無提供者的同鍵重播回原列，異鍵同提供者拋 IdempotencyConflict。兩例均以 pg_locks 和 pg_blocking_pids 確認等待第一筆交易的 advisory lock，最後各一列 |
| 成本彙總、跨期與租戶回歸 | 舊版僅執行窄測 | 下列回歸涵蓋幣別精度、截止點前後及當下補正、匯出與跨租戶參照 |

在上述隔離環境設定 ENG02_ADMIN_DATABASE_URL 與 ENG02_APP_DATABASE_URL 後執行：

- `python -m pytest -q tests/db/full_v1_billing/test_operational_cost_uuid_replay.py` 舊版退出 1，14 失敗、2 通過。修正版退出 0，16 通過。兩輪均無略過。
- `python -m pytest -q tests/db/full_v1_billing tests/db/test_billing_settlement_cost.py tests/db/test_cross_tenant_reference.py tests/db/test_tenant_isolation.py` 修正版退出 0，含上述案例共 64 通過、0 略過，2 則既有 jsonschema.RefResolver 棄用警告。
- `python -m py_compile db/repository/billing_repository.py tests/db/full_v1_billing/test_operational_cost_uuid_replay.py`、`python3 scripts/check_secret_hygiene.py`、`python3 scripts/validate_repository.py` 均退出 0。

未執行真實供應商、正式帳務、部署或外部驗收。Antigravity2 獨審及 hosted CI 依 handoff 的同一候選 SHA 追蹤。
