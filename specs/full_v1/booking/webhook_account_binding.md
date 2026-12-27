# FV1-BOOKING-DEV-9 訂位回調的帳號歸屬

原卡 FV1-BOOKING 從 `services/fulfillment/service.py` 的
`FulfillmentService.process_booking_webhook` 接回。本次以 dev
`c1a860cc83f8b48d0d4d0de10519a4f3fa8f8281` 為基線，延續
[操作隔離](operation_isolation.md)及[查核帳號綁定](reconciliation_account_binding.md)。
原卡候選不變。EXECUTION、DELIVERY、跨業態驗收仍由原卡追蹤。

## 接收與套用

- 呼叫端在租戶交易內使用接收路由已綁定的連接器。方法簽名不變。
  `booking_account` 核對連接器租戶及帳號 UUID。事件內容、producer 和外部編號都不能指定帳號。
  現有呼叫端在 `tests/db/test_fulfillment_workflow.py` 和
  `tests/db/full_v1_booking/test_booking_operation_isolation.py`，已更新跨租戶拒絕預期。
- 訂位根任務先以 `_assert_booking_binding` 從不可變批准重建請求，核對 manifest、雜湊、
  完成條件與 `_require_booking_source` 的庫存帳號。錯置時拋出 `WorkPhaseMismatchError`，
  不占用任何帳號的事件 ID。既有訂位沿用歷史批准查證，不重新派送。
- `db/migrations/0005_idempotency_outbox_inbox.up.sql` 的唯一鍵依序包含 tenant_id、
  connector_account_id、environment、producer、source_event_id。環境取自帳號，收件沿用
  `outbox_inbox_repository.record_inbound_event`。舊 NULL 帳號列無可靠歸屬，不回填或跨帳號取用。
  非訂位、找不到的任務及已終止的合法回調只留收件紀錄。同鍵不同內容由原 repository 隔離。
- 僅 WAITING／UNKNOWN 可取租約。競租失敗保留 RECEIVED，重播沿用原 inbox ID。
  `_require_same_booking` 及 `_require_booking_source` 再核對租約回傳列，異常由呼叫交易回滾。
  驗證嘗試、訂單、Work 與證據沿用原流程，通知另有自己的任務。

## 驗收證據

[基線反例 463abbf6edbf46f63a63b5e0a5892083e574c131](https://github.com/ajoe734/travel-ai-platform/actions/runs/50163156137/job/154691248769)
只新增兩個案例。`pytest tests/db -v` 退出 1，495 過、2 敗、9 警告。
GitHub Actions 使用隔離 PostgreSQL 16、正式 migration 與 app_role。
下表新增案例位於 `tests/db/full_v1_booking/test_webhook_account_binding.py`。

| 觸發情境 | 正式路徑及判定 | 基線差異 |
| --- | --- | --- |
| 同租戶 B 確認或拒絕 A 的 UNKNOWN | test_wrong_account 逐列比較租約、嘗試、觀察、Work、訂單、證據及升級，A 隨後套用一次 | 原本 B 把 UNKNOWN／1 改成 DONE／2 或 FAILED／2，A 同 ID 均得到 conflict |
| 快照與雜湊一起替換 | test_snapshot_substitution 核對原批准，並在取租約時注入變動，執行正式 UPDATE RETURNING 後回滾 | 修正版新增，未在基線注入 |
| A、B 各有合法 WAITING 訂位 | test_independent_inbox 以同一事件 ID 分別確認、拒絕並重播，B 衝突後只隔離 B，A 保留 PROCESSED | 基線寫入 NULL，兩帳號共用去重鍵 |
| 競租或無帳號 | test_received_replay 比較競租前後，原 ID 只對應一次 VERIFY 與一筆證據，通知任務、嘗試及模擬發送各一次 | 基線已有競租重播，本次增加 B 干擾與通知檢查 |
| 非訂位與終態 | test_timeout_isolated 及 test_duplicate_and_stale_webhook_never_regress_an_already_terminal_task 保留原操作隔離與終態 | 跨租戶連接器改在收件前拒絕 |

外部預約、身分確認和通知使用合成替身。競租以持有中的租約及受控時間驗證。
沒有執行真實供應商驗簽、發送、部署或外部驗收。最終候選的同版 CI 與 Antigravity2
獨審以 PR 和候選紀錄為準。

[修正版 a0081e65dc325a12a71b118316f79eaf4d458ae0](https://github.com/ajoe734/travel-ai-platform/actions/runs/50163654110/job/154692986718)
執行相同 DB 命令退出 0，501 過、0 敗、0 略過、9 警告。上表全過，含新增 6 例，
並通過 booking、fulfillment、授權與備份還原重啟回歸。
[同輪驗證](https://github.com/ajoe734/travel-ai-platform/actions/runs/50163654110)
的 migration 升降及重建、`python3 scripts/validate_repository.py`、
`python3 -m pytest tests --ignore=tests/db -v` 均退出 0，非 DB 1571 過、307 警告。

## FV1-APP-SINGLE-ENTRY v1.1 的訂位環境

基線 `9252e4c3`。派送、原鍵查核、回調與完成證據共用 `booking_account`。
依 ProviderAccount 與資料庫環境列舉，production、sandbox、test 分別記為
PRODUCTION、SANDBOX、MOCK，亦接受已正規化的列舉。隔離 ReservationSource 明確使用 test。
未識別環境拒絕首次派送、查核與收件。既有證據及歷史冪等鍵不重寫。
[test_quote_refresh](../../../tests/full_v1/booking/test_quote_refresh.py) 使用替身核對三種環境與拒絕時點。
