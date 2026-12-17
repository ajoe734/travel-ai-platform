# FV1-AFTERCARE-DEV-4 Credit 首次同鍵預留

2026-12-18。基線為 dev `9a0f7c5c85e937bdaff2369881261b56b68c76ea`。整合後由 FV1-AFTERCARE 接回 [Credit 使用規則與 SD-M-08](../../../docs/sd/credit-and-refund.md)。本次只驗證資料庫預留，母卡的正式訂單、渠道與帳務整合仍待外部驗收。

## 判斷順序

[0009 migration](../../../db/migrations/0009_remedy_credit_complaint.up.sql) 對 `credit_usage_reservation` 設有 `UNIQUE (tenant_id, redeem_operation_key)`、租戶隔離政策與帳戶、grant、訂單的複合外鍵。搜尋全庫，唯一寫入預留的入口是 [credit_repository.py](../../../db/repository/credit_repository.py) 的 `reserve_credit_usage`。基線直接呼叫者只有 [test_credit_remedy.py](../../../tests/db/test_credit_remedy.py)，未找到上層訂單服務呼叫端。

原查詢的 `FOR UPDATE` 鎖不到尚未提交的首筆。等待帳戶鎖後，舊流程直接查餘額並嘗試新增。沿用 [#78](https://github.com/ajoe734/travel-ai-platform/pull/78) 的交易鎖做法，在首次查詢前，以 Credit 使用前綴、正規化租戶 UUID 和完整操作鍵取得 `pg_advisory_xact_lock`。帳戶與 grant 不參與鎖鍵。雜湊碰撞只會增加等待，仍以原租戶與完整鍵查列。

在預設 READ COMMITTED 下，下一條獨立 SQL 讀到首筆提交結果，依帳戶、grant、訂單、金額與幣別比對。重播沿用既有 ID，內容改變拋出 `IdempotencyConflict`。首筆回滾或鍵尚未使用時，沿用先帳戶再 grant 的鎖順序與原餘額檢查。未變更 schema、隔離級別或交易邊界。未驗證更高隔離級別。

## 可重跑證據

兩版都由 Repository validation 的 db-repository-tests 執行 `pytest tests/db -v`，使用隔離 PostgreSQL 16、正式 migrations、app_role 與合成資料。[新測試](../../../tests/db/full_v1_aftercare/test_credit_same_key_reservation.py) 的 `_race` 在兩條連線各使用 `tenant_transaction`，由 `pg_blocking_pids` 確認首筆阻擋第二筆才結束首筆交易。`_check` 核對租戶完整預留列，另用新鍵測試超出剩額一單位遭拒及正剩額可全用，探測後回滾。

- [只加測試的基線 172a4c18872937f55bd9cff734f3a036488d300f](https://github.com/ajoe734/travel-ai-platform/actions/runs/50111118879/job/154508041279) 退出 1，246 通過、7 失敗、0 略過。
- [修正版 71bd6a871dcc271279cd73c4dc6112e49371f04b](https://github.com/ajoe734/travel-ai-platform/actions/runs/50111385481/job/154508977806) 退出 0，253 通過、0 失敗、0 略過。兩版均有 9 項警告。修正版 validate 與 db-migration-lifecycle 也通過。

| 觸發情境與測試 | 基線結果 | 修正後結果 |
| --- | --- | --- |
| test_same_key_replays_once，全額 100 | InsufficientCreditBalance | 同一 ID 與完整回傳，僅一筆 HELD，剩 0 |
| 同上，30 | UniqueViolation | 同一結果，僅一筆 HELD，剩 70 |
| test_same_key_conflict，逐一更換帳戶、grant、訂單、幣別或金額 | 前四項 InsufficientCreditBalance，金額 UniqueViolation | 五項均 IdempotencyConflict，捕捉後同交易 SELECT 成功並提交，只占用原 70 |
| test_first_rollback | 通過 | 首筆 100 回滾，等待者以自己的 ID 預留 30，重播一致 |
| test_different_keys_cannot_overspend | 通過 | 兩鍵各 60，第二筆拒絕，剩 40 |
| test_same_key_other_tenant_commits_first | 通過 | B 先提交，A、B 各一筆，剩 0 與 70 |
| test_credit_remedy.py 使用、消耗與沖回競爭 | 通過 | 消耗一次，沖回競爭保留外層交易 |
| test_refund_concurrency.py、test_refund_same_key_concurrency.py、test_refund_reconciliation_concurrency.py | 15 項通過 | 15 項通過，含不同鍵、同鍵及 PENDING／UNKNOWN 查核 |

最終文件提交後的候選 SHA、PR、同版 CI 與 Antigravity2 獨審由 FV1-AFTERCARE-DEV-4 的候選流程追蹤。以上資料庫測試未操作真實供應商或正式帳務。
