# FV1-BOOKING-DEV-6 訂位通知重播

接回 FV1-BOOKING 的訂位後通知與 SD-W-09 補送。基線為含 7edfa09b 的
dev `7cdac3df05f674e6bfe32fb87873ea9ca6cfbac8`。本卡只修改
`services/fulfillment/service.py` 的通知流程。未代行母卡正式執行、
必要通知送達、跨業態驗收或上線，測試的訂位供應商和 notifier 均為替身。

## 操作識別與查核責任

- `FulfillmentService.send_notification` 使用呼叫端的 tenant transaction。
  `_notification_task` 接受 UUID 物件與帶連字號的 UUID 字串，大小寫等價。
  依 migration 0002、0004 的 UUID 欄位，先查 `accept_order` 建立的
  `work_context` ORDER 關聯與同租戶 `order_record`，鎖定後才查歷史任務。
  新鍵為 `notification.send:<小寫標準 UUID>:<原渠道>`，snapshot 的
  order_id 使用同一字串。不同渠道各自建任務。
- 以同租戶、operation、渠道查鍵或 snapshot 任一符合的歷史任務，包含
  大小寫、無連字號、括號及 urn:uuid: 表示。只有唯一任務且 Work、原鍵、
  原 snapshot、request_hash 與通知後置條件一致才接續。不改歷史鍵與證據。
  多鍵或不一致時拋出 `TaskLeaseContendedError`，由原 Work 查核原任務，
  保留原狀態與既有 escalation，不挑選其中一筆補送。
- `_check_notification_history` 只放行無紀錄的 NEW 或每次均明確收到
  FAILED 且無送達證據的 FAILED。DONE 重播核對原鍵的 notifier 成功觀察，
  或 RECONCILE 成功與同任務送達證據。保留原 lease、fence、attempt 流程。
  只有布林 False 表示明確失敗。逾時、連線中斷、非布林回應記 UNKNOWN
  並開立查核 escalation，重播不派送。呼叫端仍須提交交易才能持久化。
- 已核對 `tests/db/test_fulfillment_workflow.py` 的失敗與補送入口，
  `scripts/full_v1_recovery.py` 的 UNKNOWN 拒送及
  `_reconcile_notification_in_tx` 查核後重播。後者直接建立合成任務時已使用
  標準字串。`services/delivery/receipt_replay.py` 依通知 ID 唯讀投影，
  不經本入口派送，沒有新增第二條派送路徑。

## 可重跑證據

GitHub Actions 的 `db-repository-tests` 使用隔離 PostgreSQL 16、正式 migration
及 app_role，執行 `pytest tests/db -v`。下表案例位於
`tests/db/full_v1_booking/test_notification_order_uuid_replay.py`。

| 驗收情境 | 入口及判準 | 實跑證據 |
| --- | --- | --- |
| 同訂單成功重播 | test_success_replay，標準字串再大寫，修正後另先傳 UUID 物件 | [8360eef8 基線](https://github.com/ajoe734/travel-ai-platform/actions/runs/50149163624/job/154641837626) 任務、attempt、呼叫為 2/2/2，退出 1，406 過 1 敗 0 略過。修正後 1/1/1 |
| 明確失敗補送 | test_retry_only_explicit_failure，跨交易 FAILED → DONE → DONE | 1/2/2，原 booking.create、attempt、觀察、completion_evidence 與 Work 完成紀錄逐次相同 |
| 識別及隔離 | test_scope_and_invalid_id 拒絕非法輸入、錯配 Work、跨租戶訂單 | 拒絕時零派送，另訂單與另渠道獨立 |
| 歷史鍵及矛盾 | test_unique_legacy_key、test_stop_for_reconciliation | 唯一大寫鍵沿用，成功零補送、失敗一次補送。UNKNOWN、狀態與觀察衝突、多鍵均停送 |
| 併發及未知結果 | test_concurrent_aliases、test_uncertain_dispatch_is_not_retried | 兩條連線同任務一次派送。逾時、斷線、無回應各留一筆 OPEN 查核，重播零補送 |

[420e4d36 第一輪](https://github.com/ajoe734/travel-ai-platform/actions/runs/50149671579/job/154643645631)
前四列共 10 例與既有回歸，退出 0，416 過、0 敗、0 略過。

[171dd893ad0819e17c1456104c2791d1c073b35f 完整實作](https://github.com/ajoe734/travel-ai-platform/actions/runs/50149972656/job/154644729906)
涵蓋全部五列，改用租戶 B 自己的 Work 驗證外租戶訂單拒絕。
14 個新增案例及既有 `test_notification_failure_is_separate_from_booking_success`、
`test_notification_failure_retries_once_then_done_is_idempotent` 均通過。
全 DB 退出 0，420 過、0 敗、0 略過、9 個警告。migration 與 validate 成功。
本機 `python3 scripts/validate_repository.py`、對兩個 Python 檔執行
`python3 -m py_compile` 及 `git diff --check` 均退出 0。本機未啟動資料庫。
後續只補此驗收文件。交審 SHA 及同版 CI 詳見
[分支驗證](https://github.com/ajoe734/travel-ai-platform/actions/workflows/repository-validation.yml?branch=codex%2Ffv1-booking-dev-6)
與 PR，獨審由 Antigravity2 記錄。
