# FV1-BOOKING-DEV-7 訂位查核與回調的操作隔離

接續 dev `ce889445f3e5fb33df24a4f5cd3873f60a47e225` 與
[DEV-6 通知重播](notification_order_uuid_replay.md)。原卡 FV1-BOOKING 在
`services/fulfillment/service.py` 的 `reconcile_booking`、`process_booking_webhook`
接回本修正。原卡候選與外部驗收維持原狀。

## 判定與拒絕契約

- `db/migrations/0002_work_execution.up.sql` 的任務以租戶與 ID 定位。
  `approve_consent` 和 `_notification_task` 都建立 ACTION，兩者可共用 Work、
  訂單和 UNKNOWN 狀態。`_is_booking_root` 要求無父任務、ACTION、
  `booking.create`，且業務鍵須為 `booking.create:<快照中的非空 quote_id>`。
- `dispatch_booking`、`cancel_booking`（含改期）及查核先判定根任務。
  查無或跨租戶拋 `TaskNotFoundError`，操作不符拋 `WorkPhaseMismatchError`。
  僅合法訂位終態可在查核回傳 `ALREADY_TERMINAL_NO_OP`。
  `scripts/full_v1_recovery.py` 的重啟與還原重播均傳入訂位 ID，無須調整呼叫。
- 回調先由 `outbox_inbox_repository.record_inbound_event` 保存原文。錯誤操作
  與查無任務沿用已處理、`applied=False` 的回覆，跨租戶不回傳任務狀態。
  同來源同內容去重，異內容保留原文與衝突副本並隔離。合法訂位競租失敗
  仍保留 RECEIVED，允許用原事件重播。
- 查核與回調在取租約前判定，並複核 `acquire_lease` 更新後回傳的列。
  外部 I/O 後由 `_task_held_by_fence` 再核對根任務與租約序號。
  既有批准驗證、通知查核及逾時停送規則不變。

## PostgreSQL 驗收

GitHub Actions Repository validation 的 `db-repository-tests` 以 PostgreSQL 16、
正式 migration 與 app_role 執行 `pytest tests/db -v`。只使用合成資料、
ExperienceReservationMock 及模擬 notifier。案例在
`tests/db/full_v1_booking/test_booking_operation_isolation.py`，沿用 DEV-6 的
`booked`，通知拋 TimeoutError 並提交後另開連線。下表數對為租約序號與嘗試筆數。

| 情境與入口 | [基線 86724d6478283be69ed601287339a96ec9c6c252](https://github.com/ajoe734/travel-ai-platform/actions/runs/50153579853/job/154657402647) | 修正後驗收條件 |
| --- | --- | --- |
| test_timeout_isolated 查核 | 查詢 1 次，UNKNOWN 1/1 → UNKNOWN 2/2 | 拒絕且查詢 0 次，UNKNOWN 1/1 |
| CONFIRMED 回調 | 查詢 0 次，UNKNOWN 1/1 → DONE 2/2 | 不套用，UNKNOWN 1/1，原文去重及衝突隔離 |
| REJECTED 回調 | 查詢 0 次，UNKNOWN 1/1 → FAILED 2/2 | 不套用，UNKNOWN 1/1，原文去重及衝突隔離 |
| 租戶與重送 | 三例均改動訂位或 Work 完成紀錄 | 跨租戶不可取得任務。逐列比較任務、嘗試、觀察、訂單、Work、升級與完成證據，重播後 notifier 累計一次 |
| test_terminal_replay_requires_booking_root | 修正版新增 | DONE 訂位無操作，DONE 通知拒絕，均零查詢 |

基線只加前三個參數案例，退出 1，454 過、3 敗、0 略過。
[修正版 2dbadb33e86ab528b85154877d79a60bc7697347](https://github.com/ajoe734/travel-ai-platform/actions/runs/50153953258/job/154658722535)
上表全數符合，退出 0，458 過、0 敗、0 略過、9 個警告。包含新增 4 例、
`test_fulfillment_workflow.py` 19 例（含 UNKNOWN 查核、回調重播與競租）、
`test_authorization_use.py` 8 例、`test_notification_order_uuid_replay.py` 14 例。
同輪 migration 與 validate 成功。本機 `python3 scripts/validate_repository.py`、
對異動 Python 檔執行 `python3 -m py_compile` 與 `git diff --check` 退出 0。
本機未啟動資料庫，未執行真實訂位、通知或部署。

後續提交僅補此文件。最終 SHA 與同版 CI 見
[分支驗證](https://github.com/ajoe734/travel-ai-platform/actions/workflows/repository-validation.yml?branch=codex%2Ffv1-booking-dev-7)
及 PR，獨審由 Antigravity2 記錄。
