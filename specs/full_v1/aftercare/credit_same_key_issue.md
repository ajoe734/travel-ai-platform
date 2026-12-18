# FV1-AFTERCARE-DEV-5 Credit 首次同鍵發放

2026-12-18，基線為 dev `d18de64ef82e1fc88afe15a9f0169cca72376959`，已包含 `ea4b859dc289eb9f8583675c2268b36e013025e3`。合併後由 FV1-AFTERCARE 接回 [Credit 與退款執行規格 §6.2](../../../docs/sd/credit-and-refund.md)。範圍限平台自管台帳，未執行真實發放、供應商操作、部署或母卡外部驗收。

## 競爭與修正

[0009](../../../db/migrations/0009_remedy_credit_complaint.up.sql) 以 `UNIQUE (tenant_id, grant_operation_key)` 約束 grant。基線全庫搜尋 `issue_credit_grant` 與 `INSERT INTO credit_grant`，唯一寫入入口是 [credit_repository.py](../../../db/repository/credit_repository.py) 的 `issue_credit_grant`。直接呼叫端只有 [test_credit_remedy.py](../../../tests/db/test_credit_remedy.py) 的 `_grant` 與條款測試，既有參數及交易邊界不變。

首筆未提交時，第二筆的 `SELECT ... FOR UPDATE` 查不到可鎖的列。即使後來等到帳戶鎖，原流程也會直接新增，跨帳戶則連帳戶鎖都不共用。

現在條款版本非空檢查後，首次查詢前一律取得 `pg_advisory_xact_lock`。以 `credit_issue:`、租戶 UUID 的標準文字、冒號及完整操作鍵做 `hashtextextended`，與預留的 `credit_usage:` 分開。雜湊碰撞只會增加等待，識別仍依租戶與完整操作鍵。未修改退款、預留、schema 或隔離級別。

在 READ COMMITTED 下，待鎖後以另一句 SQL 取得新快照。首筆提交後依原有帳戶、補救動作、金額、幣別、條款版本、範圍及起訖時間比對。相同則回傳原 grant 與原證據，忽略重試新配的 grant 和台帳 ID。不同則拋出 `IdempotencyConflict`。首筆回滾時，等待者按原流程鎖帳戶並在同一交易寫入 grant 與 ISSUE。無未鎖查詢的替代入口，也未攔截唯一限制錯誤。未驗證更高隔離級別。

## 驗收紀錄

[新增測試](../../../tests/db/full_v1_aftercare/test_credit_same_key_issue.py) 的 `_race` 以兩條 app_role 連線呼叫正式入口，重試使用大寫租戶 UUID。首筆透過 `pg_blocking_pids` 確認等待後才提交或回滾。`check_issue` 核對租戶內全部 grant 和台帳列，再以正式預留確認多一單位遭拒、全額可用，最後回滾探測。

Repository validation 的 db-repository-tests 使用 PostgreSQL 16、正式 migrations、合成資料與 `pytest tests/db -v`。兩版測試相同。

- [只加測試 ebdb61ce213f899cf90973db06363a1cc43e9afc](https://github.com/ajoe734/travel-ai-platform/actions/runs/50115078890/job/154521961945) 退出 1，281 通過、9 失敗、0 略過、9 警告。
- [修正版 11b172b127c77a0d619b97883691af1050d6e697](https://github.com/ajoe734/travel-ai-platform/actions/runs/50115388951/job/154523052207) 退出 0，290 通過、0 失敗、0 略過、9 警告。兩版 validate 與 db-migration-lifecycle 均通過。

| 情境與驗收位置 | 基線 | 修正版 |
| --- | --- | --- |
| test_same_key_replays_once | UniqueViolation，違反 credit_grant_tenant_id_grant_operation_key_key | 完整回傳一致，只有首筆 grant、ISSUE，餘額 100 |
| test_same_key_conflict 更改帳戶、金額、條款版本、範圍、起日、迄日或補救動作 | 7 項 UniqueViolation | 7 項 IdempotencyConflict，同一交易仍可查詢並提交，僅原帳戶有一筆發放，餘額 100 |
| 同測試更改幣別 | InsufficientCreditBalance | IdempotencyConflict，原 TWD 帳務與餘額 100 不變 |
| test_first_rollback | 通過 | 首筆回滾，僅等待者的 grant 和 ISSUE，餘額 30 |
| test_same_key_other_tenant_commits_first | 通過 | B 在 A 提交前完成，各一筆，餘額分別為 A 100、B 30 |
| test_credit_remedy.py 發放重播、條款、單次消耗、並發防超用與沖回競爭 | 通過 | 通過 |
| [同鍵預留](../../../tests/db/full_v1_aftercare/test_credit_same_key_reservation.py) | 10 項通過 | 10 項通過 |

本機未執行 PostgreSQL，使用上述 hosted job。最終文件提交的 SHA、PR、同版 CI 與 Antigravity2 獨審由本卡候選流程記錄。請複核首次查詢前已無未序列化的舊路徑。
