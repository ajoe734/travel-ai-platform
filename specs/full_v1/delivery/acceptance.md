# FV1-DELIVERY 訂單通知與補送 v2

基線 `5d5814f7e69e66eb979619bcab3d0581aa833cfe`，含 DEV-13 合併版
`76ea86e6caaac89bfad2e5108f42da5d47ae24ac` 和 FV1-EXECUTION。沿用
[原結果與派送事件](notification_events.md)、[重播](receipt_replay.md)、[補送](resend_policy.md)
與 migration 0014 的 notification_condition。事件仍使用 v1，任務 postcondition_version
為 notification-v2，delivery_requirement 固定 DELIVERED。

## 服務契約

- FulfillmentService 的 worker_connection_factory 須供應新的空閒連線，據點以可信
  worker_actor_id 進入 store_transaction。呼叫端負責登入與可見 Work 授權。
  新版 send_notification 只收 tenant_id、work_id、notification_id 和 worker 名稱。
  已加入組織的 TEST 據點僅允許讀回舊版 DONE。未加入組織的 TEST 保留原合成 notifier 測試。
- 設定於服務端的 delivery 適配器提供三個介面。plan(conn, tenant_id, work, order)
  在交易中讀取正式行程、已取得的憑證版本和聯絡偏好，回傳 Notice 清單。
  authorize(conn, tenant_id, work, task, now) 在授權鎖內依完整任務、操作者、現行政策與批准
  判斷，每次首送或補送只接受 True。兩者僅可查本地資料。send(tenant_id, attempt_id,
  business_key, snapshot) 在提交後傳遞原結果，回傳已驗簽的 kind、source_event_id、
  source 三欄或 None。非同步驗簽端以相同欄位及實際嘗試識別呼叫 receive。
  來源帳號、環境與 producer 取自渠道驗證上下文。這些介面不直接暴露給模型。
- 訂房確認交易呼叫 plan_order。來源暫時不可用時保留 VERIFYING、plan_pending 事件及跟催，
  resume_notification_plan 只接續計畫。異動服務在更新正式 order_record 並遞增 revision
  的同一交易呼叫 plan_order，提供該版完整提醒及本次要發的通知。例外須回滾該異動交易。
  CONFIRMATION、CHANGE、CANCELLATION 引用正式預訂參考，VOUCHER 引用已出票版本。
  PRE_TRIP、PICKUP、FOLLOW_UP 需含 offset 與 IANA 時區。只有 FOLLOW_UP 可選 MARKETING。
  可撤換提醒不設定為訂房結案條件。舊必要通知遇到訂單異動保留人工替代責任。
- dispatch_due_notifications 掃描據點未送到期項目。send_notification 在訂單、Case、
  Work 與事件鎖內檢查版本、控制權、能力、用途同意、到期及原結果。來源回執確認 FAILED
  才可明確補送。未收到回執時保留 UNKNOWN，包含保留派送後程序中斷的情況。
  review 可重播及接續跟催。notification_center 以 Work 為範圍讀取嘗試、回執、
  已讀、到期及下一步，不新增派送。必要送達證據引用 inbox 原文雜湊及來源。
  只由訂房驗證器結清 booking-completion-v1。其他工作由原領域負責查核。

## 驗收紀錄

正式 PG 案例在 [test_order_delivery.py](../../../tests/db/full_v1_delivery/test_order_delivery.py)。
使用 PostgreSQL 16.2、migration 0001–0014、app_role、合成據點與正式授權及履約儲存。
供應商、計畫來源、通知批准判斷及渠道 I/O 採測試替身。下表的命令代號對應下節。

| 驗收項 | 依據及修改位置 | 基線與修正結果 | 證據 | 未驗範圍 |
| --- | --- | --- | --- | --- |
| 014、024 訂房及憑證補送 | fulfillment/service.py 的 send_notification、delivery/service.py 的 _reserve | 舊版只收布林值，新增測試確認兩次嘗試同鍵同 ticket@7，訂位只有一次 | PG 的 test_only_resend_original_then_late_delivery | 真實出票及渠道 |
| 045 去重、取消、改期及用途 | delivery/orders.py 的 plan_order、dispatch_policy.py | 新增排程重播同 ID，改期換版、取消撤銷，失效渠道留下責任 | PG 的 test_schedule_and_channel、test_initial_dispatch_policy、test_resend_policy，單元 test_order_time | 真實行程來源與偏好同步 |
| 049 必要送達、已讀及接手 | _complete_booking、_sync、_finish_booking、_action | 基線觸發 outstanding work obligation 回滾。修正後任務 DONE、Work VERIFYING，READ 或 ACCEPTED 不解除，送達才完成。接手或拒絕授權後零發送 | 重現、PG 的 test_existing_required_condition_keeps_booking_verified、test_due_and_takeover 及晚到回執 | 真實人員與旅客操作 |
| 035、055 跟催、重啟及亂序 | resume_notification_plan、receive、review 與 replay_notification | 新增來源中斷接續、新 worker 補送、錯誤來源待查、晚到送達不倒退。通話及退款責任沿用原工作，通知不寫退款 | PG 的 test_plan_unavailable_does_not_undo_booking、test_unknown_and_wrong_source_never_resend 及既有 recovery 演練 | 未做真實通話退款串接，還原演練沿用既有合成案例 |

## 重跑與結果

- 重現使用 `python -m pytest tests/db/full_v1_delivery/test_order_delivery.py -q --tb=short`
  的首個案例。基線 5d5814f 失敗 1 項，exit 1，check_work_completion 拒絕結案。
  f5d5d88 通過 1 項，exit 0。
- 974614b 的完整非 DB 測試有 6 項舊版 v1 訂位替身無法迭代新增責任查詢，exit 1。
  385a732 按正式契約區分，connector_success、booking 與 delivery 窄測通過 249 項。
- 單元與非 DB 回歸在 385a732 執行 `python -m pytest -q tests --ignore=tests/db --tb=short --disable-warnings`，
  2943 passed、298 subtests passed，exit 0。
- PG 在 974614b 執行 `python -m pytest -q tests/db/full_v1_delivery tests/db/full_v1_booking tests/db/test_fulfillment_workflow.py tests/db/full_v1_execution tests/db/full_v1_recovery --tb=short --disable-warnings`，
  287 passed，exit 0，包含 pg_dump、pg_restore 和獨立程序重播。385a732 再跑
  `python -m pytest -q tests/db/full_v1_delivery tests/db/full_v1_booking tests/db/test_fulfillment_workflow.py --disable-warnings --tb=short`，
  217 passed，exit 0。上述兩組有重疊，未加總。未執行全部 DB、瀏覽器、真實外部驗收或部署。
- 靜態檢查使用 `python3 scripts/validate_repository.py` 與 `git diff --check origin/dev`。
  候選僅另補本文件，完整 SHA、PR 與 hosted CI 由原任務 handoff 及 GitHub bus 留存。
