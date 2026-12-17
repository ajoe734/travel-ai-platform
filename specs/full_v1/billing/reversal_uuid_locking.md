# FV1-BILLING-DEV-8 結算沖回 UUID 鎖定 v1

母卡 FV1-BILLING 在正式退款成功後接回
[billing_repository.record_settlement_reversal](../../../db/repository/billing_repository.py)。
原卡候選與外部驗收維持原流程。

[0013](../../../db/migrations/0013_billing_settlement_cost.up.sql) 的 settlement_entry
以 uuid 保存租戶、原列及退款身分。不同退款可分別新增調整列，唯一約束無法限制總額。
現有直接呼叫在 test_billing_settlement_cost.py 與 test_business_fee_replay_and_reversal.py。
db.tenant_transaction 設定 RLS 上下文，rows.normalize 只處理回傳值，兩者都沒有統一輸入。
舊版直接以輸入字串產生 advisory lock，導致兩筆交易可同時讀到尚無沖回的餘額。

兩個共用 settlement 業務鍵的寫入入口各增加一次 SELECT，先用 PostgreSQL
`uuid::text` 取得資料庫接受的標準表示。record_settlement_entry 處理 tenant、order
及可空的 contract_version，record_settlement_reversal 處理 tenant、original_entry
及 refund。保留業務鍵與 basis 原文、_lock_keys 去重排序、交易鎖及 app_role 權限。
沿用預設 READ COMMITTED，等待結束後再以新查詢讀取累計。未測其他隔離層級。

## 實跑證據

本機 PostgreSQL 16.2、psycopg 3.3.10，使用私有 Unix socket、合成資料與兩條
app_role 連線。[回歸檔](../../../tests/db/full_v1_billing/test_reversal_uuid_locking.py)
由付款 120 建立金額 100 的結算原列與兩筆不同鍵的成功退款各 60。
第一筆保留交易，以 pg_blocking_pids 確認第二筆受第一筆阻擋，最長觀測 5 秒。

| 情境 | 基線 2c436e809d4a8026a9aa88d4fd01914d5be2af45 | 修正 1b7d48f57bf6ae4cae461c069cc0206f4cfe4b06 |
| --- | --- | --- |
| test_source_lock 分別省略原列或租戶 UUID 連字號，第一筆提交 | 第二筆也成功，未拋超額錯誤 | 兩案均等待後拒絕第二筆，僅第一筆 −60，餘 40 |
| 同上，第一筆回滾 | 兩案均未觀測到等待 | 等待後第二筆成功，僅第二筆 −60，餘 40 |
| test_replay_alias、test_sale_replay_alias | 同鍵改 UUID 表示均誤報衝突 | 回傳原 ID，列數不變，沖回改 59 仍拒絕 |
| 既有沖回、截止快照與租戶隔離 | 此輪基線只跑新增案例 | test_reversal_occurrence_boundary、test_business_fee_replay_and_reversal 等均通過，保留原入帳前拒絕、等時與跨租戶邊界 |

基線以 git archive 抽出 db 與 tests/db，放入修正版測試檔後執行第一行，退出 1，
0 通過、6 失敗、0 略過。修正版執行第二行（含第一行），退出 0，41 通過、
0 失敗、0 略過，另有兩則既有 jsonschema.RefResolver 棄用警告。第三行退出 0。

```sh
python -m pytest -q tests/db/full_v1_billing/test_reversal_uuid_locking.py
python -m pytest -q tests/db/full_v1_billing tests/db/test_billing_settlement_cost.py tests/db/test_cross_tenant_reference.py tests/db/test_tenant_isolation.py
python3 scripts/validate_repository.py
```

文件提交後同版重跑結果與候選 SHA 記在交接。Antigravity2 獨審與 hosted CI 由候選流程追蹤。
未呼叫真實供應商、執行真實退款或上線。
