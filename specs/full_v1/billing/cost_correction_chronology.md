# FV1-BILLING-DEV-13 營運成本補正時間 v1

從含 DEV-12 的 dev `a3215d6f3c7ad612d86564442c2e8c22fba763ef` 接續。
母卡 FV1-BILLING 取得供應商最終用量後，以同租戶、同業務鍵接回
[record_operational_cost](../../../db/repository/billing_repository.py)，
再由 [read_details](../../../services/billing/export.py) 讀取截止明細與重算。
直接呼叫端目前在 tests/db/test_billing_settlement_cost.py 和 tests/db/full_v1_billing/。
本卡不改母卡候選，正式工作結果及外部驗收仍由母卡追蹤。

[0013](../../../db/migrations/0013_billing_settlement_cost.up.sql) 的 occurred_at 為 timestamptz。
複合外鍵核對租戶、案件、成本類型及適用的訂單，CHECK 限制金額和補正形態，
唯一索引限制每筆原列只能補正一次，觸發器禁止改寫。
[0014](../../../db/migrations/0014_full_v1.up.sql) 限制據點存取。兩者均未比較跨列時間。

沿用業務鍵鎖、身分核對與既有重播判斷。僅在新增 :final 前交由 PostgreSQL 比較
兩個 timestamptz。補正早於 INCOMPLETE 就拋 RepositoryError，等時允許。
因此若補正早於排他截止點，原列也一定可見。未改直接 SQL 權限、既存資料或讀取邏輯。

## 重現與驗收

[回歸案例](../../../tests/db/full_v1_billing/test_cost_correction_chronology.py)
使用私有 Unix socket 隔離 PostgreSQL 16.2、正式 migration 0001 至 0014、
StoreSession、app_role 及合成資料。pytest 8.3.4、psycopg 3.2.3。
僅加測試的舊版為 `34203a45257560b1d06078c2cdfbc0fba86bc352`，
修正版為 `8105e13bd60e598f123e7e0b6d5ae5db62acfb63`，後續僅補本文。

| 觸發與入口 | 舊版結果 | 修正版結果 |
| --- | --- | --- |
| test_early_correction_preserves_cutoff_and_other_tenant 在 T 建 INCOMPLETE，T−1 秒提交 ACTUAL | 寫入成功。T−0.5 秒的 read_reconciliation_rows 只見補正，reconcile 在 reconciliation.py 第 110 行拋出 invalid cost correction | 拒絕新增，逐欄比對只剩原列。中點與 T 無成本，期末缺一筆，已知額及總額均為 null |
| 同案例跨租戶同鍵同提供者 | 前段失敗，未執行後段 | 另一租戶 T−2 秒原列可於 T−1 秒補正，原租戶仍缺一筆，之後可在 T 合法補正 |
| test_correction_boundary_and_replay 在 T、T+1 秒補正 | 兩例通過 | 兩例通過。UTC 與 +08:00 等價重播回傳同列，原列不變，共兩列。截止恰在補正時排除補正，後一微秒缺件歸零，AI_COST 已知額及總額均為 7，僅一筆來源且指向原列 |

設定 ENG02_ADMIN_DATABASE_URL 與 ENG02_APP_DATABASE_URL 後執行以下命令。

- `python -m pytest -q tests/db/full_v1_billing/test_cost_correction_chronology.py` 舊版退出 1，1 失敗、2 通過。修正版退出 0，3 通過。
- `python -m pytest -q tests/db/full_v1_billing tests/db/test_billing_settlement_cost.py tests/db/test_cross_tenant_reference.py tests/db/test_tenant_isolation.py` 修正版退出 0，97 通過，含上述 3 例。
- `python -m pytest -q tests/full_v1/billing` 修正版退出 0，11 通過。

初次合併收集兩套測試因同名 test_export.py 退出 2，依 CI 分開執行後均無略過，
各有兩則既有 jsonschema.RefResolver 棄用警告。Antigravity2 獨審及 hosted CI
依 handoff 候選 SHA 追蹤。未執行真實供應商、正式帳務、部署或外部驗收。
