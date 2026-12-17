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

## 退修紀錄（Codex 審查 `684bd37` → 本修訂）

舊候選 `684bd37cf98b32acc9672d7a2af054d2a8cf4ad6`；新候選見 handoff（本檔隨之提交）。

| # | 缺陷 | 修正 | 回歸 |
| --- | --- | --- | --- |
| 1 | 測試傳 `acct-1`／`TEST`，違反 0005 的 uuid 與 PRODUCTION/SANDBOX/MOCK | `_receipt` 改用穩定合成 UUID `CONNECTOR_ACCOUNT` 與 `MOCK` | 全部 PG 專項 |
| 2 | 只排除 QUARANTINED；DEAD_LETTER 被當證據、`receipt_kind=[]` 觸發 TypeError | 僅 `RECEIVED`／`PROCESSED` 可採信，其餘（DEAD_LETTER）列入 `unlinked` 待查；先驗 `isinstance(kind, str)` 與 tenant 自報型別；無效回執不阻斷合法證據 | `test_only_trusted_status_and_valid_types_count_and_do_not_block` |
| 3 | outbox payload 的 `**body` 可覆寫 `event_type` | 保留欄位置於 body 之後；payload 自報衝突的 `event_type`／`notification_id` 即 ValueError | `test_outbox_payload_cannot_override_event_type` |
| 4 | 只核對 operation 與 task/attempt，同租戶 B 可引用 A 的嘗試 | 讀 `execution_task.request_snapshot.notification_id`，不等於本通知（或缺漏）即 ValueError 保留待查；同一 attempt 重複於同通知亦拒絕 | `test_same_tenant_dispatch_referencing_other_notification_attempt_is_held` |

## 驗證紀錄

| 項目 | 命令 | 結果 |
| --- | --- | --- |
| 語法 | `python3 -m py_compile` 兩個 .py | 通過 |
| 模擬連線（僅 Python 判定，非資料庫） | 本機一次性腳本 | DEAD_LETTER/DELIVERED→UNKNOWN；`receipt_kind=[]`→無 TypeError 且列入 unlinked；合法 RECEIVED/DELIVERED→DELIVERED；snapshot 錯接→ValueError；payload event_type 覆寫→ValueError |
| 通知單測 | `python3 -m pytest tests/full_v1/delivery -q` | 本機 VM 無 pytest（No module named pytest），**未執行** |
| 倉庫檢查 | `python3 scripts/validate_repository.py` | 通過 |
| 隔離 PostgreSQL 測試 `tests/db/full_v1_delivery/test_receipt_replay.py`（10 項） | 本機 VM 無 psycopg／PostgreSQL | **未執行**；交由同版 CI `pytest tests/db` |
| 真實供應商、上線 | — | 未執行 |
