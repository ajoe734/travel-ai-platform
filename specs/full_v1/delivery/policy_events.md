# FV1-DELIVERY-DEV-5 通知同意與渠道事件寫入 v1

基線 dev `dec640545a7db80a0e965f42319bd1ef0d15c7eb` 含 `ffd07e46`。
以 git grep 核對 dev 與未合併的本地及遠端分支，原有
`services/delivery/resend_policy.py` 只讀，動態串接事件名稱的
`tests/db/full_v1_delivery/test_resend_policy.py::append` 僅供測試。
本修訂補上 [補送契約](resend_policy.md) 的兩個寫入路徑，沿用 migration 0005
及原 v1 事件，不改共用 repository 或既有回執。

## 權威邊界與原卡接回

`services/delivery/policy_events.py::append_policy_event` 是內部函式。
權威服務須先核實 tenant、操作者、收件人、渠道與 DISPATCH 來源，再於
`db.tenant_transaction` 內用同一條連線更新權威資料並呼叫本函式。
異常須向外傳遞，讓外層交易一起回滾。函式不自行提交，不接受任意 payload。
交易租戶只提供隔離，並不證明同意。禁止把模型參數、外部回執或舊快照直接轉入。

- 由旅客同意管理端確認明示同意證據或撤回，傳入 GRANTED／WITHDRAWN，
  purpose 限 SERVICE 或 MARKETING。各用途獨立編版。既有
  `AuthorizationService.record_customer_consent` 可在外層交易保存確認證據，
  單筆不可變紀錄無法代表後續撤回。
- 渠道管理端獨立核實帳號授權、可達性及營運狀態，傳入 ACTIVE／INVALID，
  不帶 purpose。兩種有效事件都要提供含時區的 expires_at，統一轉為 UTC。
  到期即失效。過期事實可以留存，不能恢復補送權。
- FV1-DELIVERY 須將上述權威異動端接入此入口，並在
  `services/fulfillment/service.py::send_notification` 執行前鎖定訂單與政策，
  用 `receipt_replay.replay_notification` 重讀結果、查驗執行授權及穩定業務鍵。
  本卡只產生證據，不接線派送、重做原交易或判定 Work 完成。

## 一致性

沿用 `_stream_id`，渠道鍵取 channel_id，同意鍵依序取 subject_id、channel_id、
purpose。固定先取租戶渠道交易鎖，同意另取用途串流鎖，再於 READ COMMITTED
的新查詢以 `_history` 核對歷史。即使先取得同意，也要跨用途核對同渠道的
subject_id、connector_account_id、environment 及 producer，禁止換綁。
空串流從 sequence 1 起逐筆遞增，resource_revision 為正整數，可跳號。
同版等價重播回傳第一筆 ID，包含較新撤回後重播的舊授權。拒絕同版衝突與
未記錄的過時版本。讀端 `_active` 只接受最大版本有效且資料庫時間早於期限。

## 驗收證據

基線先以 `python -m pytest tests/full_v1/delivery/test_policy_events.py -q`
執行首個案例，1 通過、0 略過、exit 0。原行為正確阻擋，缺口是沒有正式寫入者。
實作與測試版 `31564183932c9ead2153a282522e0cdfaaff51ce`，後續只增本文件。
下表案例均在兩個 delivery 目錄的 `test_policy_events.py`。

| 觸發情境 | 正式依據與驗證案例 | 結果與限制 |
| --- | --- | --- |
| FAILED 回執自稱有同意 | replay_notification、test_failed_without_policy、test_failed_replay_and_revocation | 無政策事件無對象。正式寫入後才開放相符用途，重連後撤回、失效及舊版重播均不復權 |
| 時間邊界 | append_policy_event、_active、test_exclusive_deadline | 模擬 SQL 結果及時鐘，兩種期限前一微秒可補送，等於期限即停止 |
| 錯綁及重複首寫 | _history、test_binding_and_input、test_competing_first_write | PostgreSQL 實測租戶、收件人、來源錯綁拒絕。兩連線確認鎖等待，等價取得原 ID，異內容拒絕，僅一列 |
| 權威資料與兩流原子性 | record_customer_consent、append_outbox_event、test_authority_transaction | 模擬外部文字確認。正式 customer_consent 及兩事件重連後同時可見或全數回滾 |

本機使用含 db/requirements.txt 相依套件的 Python。
`python -m pytest tests/full_v1/delivery -q` 42 通過、0 略過。
初用缺 jsonschema 的環境導致 DB 收集失敗，換齊備環境後
`python -m pytest tests/db/full_v1_delivery -q` 因無 DSN 為 0 通過、34 略過。
[隔離 PostgreSQL 16](https://github.com/ajoe734/travel-ai-platform/actions/runs/50112272680/job/154512134563)
以 `pytest tests/db -v` 實跑 261 通過、0 略過、9 警告，含通知 34 項及其中本卡 8 項。
上述重跑、`python3 scripts/validate_repository.py` 及 `git diff --check` 均 exit 0。
最終候選與同版 CI 見本卡 handoff 及 PR checks，獨審由 Antigravity2 接續。
未執行真實渠道、原交易、部署或母卡外部驗收。
