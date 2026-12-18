# FV1-DELIVERY-DEV-4 提醒寫入 v1

基線 dev `72fc4ea1d791a8a44cdf22d4b565d6f82446ea00`。沿用營運核心 12 §9、
[通知投影](notification_state.md)、[補送契約](resend_policy.md) 和 migration 0005。
本修訂只新增內部寫入入口，未變更事件格式、派送權或母卡候選。

## 呼叫契約

FV1-DELIVERY 在權威訂單異動持鎖期間，於同一個 READ COMMITTED
`db.tenant_transaction` 先保存正式異動和對應的 notification RESULT，再呼叫
`services.delivery.reminder_events.append_reminder_event`。傳入既有連線、tenant_id、
transaction_id、purpose（提醒 slot）、resource_revision（正整數訂單版本）、
event_type、notification_id 與排程時間 due_at。交易由呼叫端提交，拒絕時應回滾。
RESULT 可尚無 DISPATCH。依 app.tenant_id、RLS、同租戶 notification v1 原始交易、
REMINDER route 與 slot 核對來源，服務或行銷用途另由 route.purpose 指定。
權威訂單版本與實際時間仍由母卡負責，不能從渠道回執或模型輸入直接呼叫。

- SCHEDULED、RESCHEDULED 要求新通知的 RESULT 版本相符，含時區時間轉為 UTC。
- CANCELLED 指向被取消的較早 RESULT，有現行排程時須是該通知。僅保存
  transaction_id、purpose，通知 UUID 存在 outbox correlation_id，禁止帶 due_at。
  即使取消先到也保留版本。已記錄的舊版等價重送回傳原事件 ID，不改現況；
  未見過的落後版本拒絕。同版異內容拋出帶既有事件 ID 的 ValueError，供呼叫端追查。
- 依 tenant 和 `_stream_id(transaction_id, purpose)` 取交易級 advisory lock，
  另發查詢取得最新快照。沿用 `_history`、`current_reminder` 驗證歷史及新投影，
  僅新事件以 `append_outbox_event` 寫入連續 sequence。版本可跳號。
  所有正式提醒寫入端須共用此入口。鎖不替代正式訂單鎖或派送授權。

母卡在 `services/fulfillment/service.py::send_notification` 接回到期查核、授權、
穩定業務鍵與實際派送。補送仍經 `replay_notification`，舊回執保留在原通知。

## 驗證紀錄

基線 `git grep -n 'notification.reminder' 72fc4ea1 -- services/delivery`（exit 0）
僅見 resend_policy 讀取。原 test_obsolete_reminder 直接建立排程、隨機改期／取消
與重複舊版。以 python3 呼叫 current_reminder，傳同範圍、版本、識別和時間的
SCHEDULED、RESCHEDULED，投影正常回傳同一提醒（exit 0），無法識別寫入類型衝突。
新入口另比對事件種類。基線本機 pytest -k obsolete 三項缺 DSN 跳過，未當成資料庫證據。

| 驗收情境 | 正式行為與 tests/db/full_v1_delivery 案例 | 結果 |
| --- | --- | --- |
| 同交易 | test_rollback_with_result 連同 RESULT、任務及提醒回滾後重連 | 無殘留 |
| 去重與追查 | test_concurrent_first_write 以 pg_blocking_pids 確認競爭，等價時區、異時衝突及取消重送 | 同 ID 或拒絕，序號 1、2 |
| 來源與隔離 | test_source_and_scope 核對錯租戶、缺 RESULT、用途、版本、時間及識別 | 拒絕且未寫入 |
| 亂序及損壞 | test_out_of_order_and_corrupt_history 注入晚到舊版與同版衝突 | 新版有效，衝突停止補送 |
| 舊回執 | test_resend_policy.py 的 test_obsolete_reminder 改走入口後重連重播 | 改期、取消、渠道失效均無補送對象 |

實作 checkpoint `6797e4521caeb53d4994c7c7e52d8577f6399adf` 的
[隔離 PostgreSQL 16](https://github.com/ajoe734/travel-ai-platform/actions/runs/50105535306/job/154488312147)
執行 `pytest tests/db -v` exit 0，241 通過、9 警告。後續補強首筆 RESULT、
歷史事件種類一致性與同版改種類測試，最終 SHA 和同版回歸見本卡 handoff 與 PR checks。
本機以 /tmp/fvenv/bin/python 分開執行 `-m pytest tests/full_v1/delivery -q`
（39 通過）及 `-m pytest tests/db/full_v1_delivery -q`（26 缺 DSN 跳過），
`python3 scripts/validate_repository.py`、`git diff --check` 均 exit 0。
外部資料為合成，未執行正式訂單異動、渠道、部署或外部驗收。
