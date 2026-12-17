# FV1-DELIVERY-DEV-2 通知回執持久化重播

基線為 dev `e7ae2a8`（含 `3dab663a`）。原卡 FV1-DELIVERY 保留原交付與外部驗收，本卡未修改原卡、
`services/fulfillment/service.py` 或其候選。沿用 `notification_state.py` 判定，不新增狀態機。

## 入口與資料來源

`services/delivery/receipt_replay.py::replay_notification(conn, tenant_id, notification_id)`，
須在呼叫端 `db.tenant_transaction` 內執行（RLS 限定租戶），全程唯讀，不發送、不寫表。

| 來源 | 內容 |
| --- | --- |
| `outbox_event` | `aggregate_type=notification`、`aggregate_id=notification_id`，依持久 `sequence`（須自 1 連續）。`schema_version=v1`；`RESULT` payload 含 transaction_id、voucher_ref、required；`DISPATCH` 含 attempt_id、task_id。其他類型、跳號即 ValueError。 |
| `execution_attempt` / `execution_task` | 每個 DISPATCH 的 attempt_id 須是同租戶、同 task_id、`attempt_kind=DISPATCH`、operation=`notification.send` 的已落盤嘗試，否則 ValueError。 |
| `inbox_event` | 渠道驗證後由 `record_inbound_event` 落盤；`raw_payload` 為 `{schema: notification.receipt.v1, notification_id, attempt_id, receipt_kind}`，receipt_kind ∈ UNKNOWN／ACCEPTED／FAILED／DELIVERED／READ。inbox id 作為 receipt_id。 |

租戶只取自資料列與呼叫端交易；payload 自報的 `tenant_id` 若不同即視為未關聯，outbox payload 內的 tenant_id 被忽略。

## 判定

- 已關聯回執與 outbox 事件交給 `project_notification`。回執無領域 sequence：
  UNKNOWN／ACCEPTED／FAILED 排在所屬 DISPATCH 之後（讓補送須先有確定失敗），
  DELIVERED／READ 排在最後，故晚到證據不倒退、不被後續補送拒絕。
- 未關聯（嘗試未知、通知不符、自報他租戶、種類不合法）：留在 inbox，列入 `ReplayResult.unlinked`，
  不更新任何通知。`QUARANTINED`（同識別不同內容）不參與判定，列入 `quarantined`；
  因此原回執被隔離後結果回到只剩其他證據（無則 UNKNOWN，保留查核）。
- 相同回執重複由 inbox 去重為單筆；重播不建立 task／attempt／outbox／inbox 或訂單等價資料。
- 只有 `DELIVERED` 滿足必要通知；ACCEPTED、READ 不滿足。

## 既有結構缺口

`execution_task` 沒有 notification_id 欄位；通知與嘗試的關聯只由 outbox `DISPATCH`（attempt_id＋task_id）
加 execution_attempt 核對提供。原卡接回時，send_notification 必須在發送前同交易寫入 RESULT 與 DISPATCH
outbox 事件（RESULT 的 voucher_ref 需不可變版本），並要求渠道回執帶 attempt_id。未做此關聯的歷史回執
只能保留為未關聯，不猜測。

## 原卡須接回

於 `send_notification` 移除 `delivered = notifier()`、布林 DONE／FAILED 與 `delivered_or_accepted`
舊判定，改用 `replay_notification`／`project_notification`，同步正式呼叫端與
`tests/db/test_fulfillment_workflow.py`。本卡不修改其他寫入者。

## 驗證紀錄

| 項目 | 結果 |
| --- | --- |
| 語法（py_compile） | 通過 |
| 以模擬連線演練重播邏輯（重複、亂序、未關聯、補送、自報他租戶） | 通過；僅驗證 Python 邏輯，非資料庫 |
| 隔離 PostgreSQL 測試 `tests/db/full_v1_delivery/test_receipt_replay.py`（7 項） | 本機 VM 無 psycopg／PostgreSQL，**未執行**；交由同版 CI `pytest tests/db` |
| 真實供應商、上線 | 未執行 |
