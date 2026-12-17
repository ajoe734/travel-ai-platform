# FV1-DELIVERY-DEV-6 通知原結果與派送事件 v1

基線為 dev `bae0103ce06aa4687835362fb9ca42bad1538133`，含 `abedf970`。
沿用 [回執重播](receipt_replay.md)、[渠道綁定](policy_events.md) 與 migration
0002、0005。原卡 FV1-DELIVERY 保留正式呼叫端替換及外部必要送達驗收。

## 呼叫契約

[notification_events.py](../../../services/delivery/notification_events.py) 的兩個函式
都回傳 outbox 事件 UUID 字串。限內部服務在 READ COMMITTED 的
`db.tenant_transaction` 使用相同連線呼叫。例外須傳出外層交易，連同業務寫入一起回滾。
兩者共用 tenant、notification 與 aggregate type 的交易級 advisory lock，等鎖後重讀
連續序號。由 `append_outbox_event` 寫入 notification v1，correlation_id 為通知 ID，
DISPATCH 的 causation_id 為嘗試 ID。相同內容重試回傳原 ID，JSONB 內容衝突拒絕。

1. 原交易完成服務在保存原結果與憑證的交易中呼叫
   `append_notification_result(conn, tenant_id=…, notification_id=…, transaction_id=…, voucher_ref=…, required=…, route=…)`。
   原服務負責確認租戶歸屬、正式交易、不可變憑證版本、必要送達布林值與收件路由。
   本入口不從文字推斷交易成功，不提供模型工具。每個通知只有序號 1 的 RESULT。
   route 限 subject_id、channel_id、purpose（SERVICE 或 MARKETING）、kind（NOTICE 或 REMINDER）。
   REMINDER 另需 slot 與正整數 revision，可在同交易呼叫 `append_reminder_event`。
2. 原卡在 `services/fulfillment/service.py::send_notification` 取代只含 order_id／channel
   的舊快照。由可信服務將 notification_id、上述完整 RESULT 欄位與從渠道管理端取得的
   connector_account_id、environment、producer 寫入 ACTION 任務 request_snapshot。
   使用穩定業務鍵及完整快照雜湊。先核實執行授權、最新同意、渠道可用性及提醒版本，
   補送須先取得 [重播判定](resend_policy.md) 的 RESEND_NOTIFICATION。
   在 `record_attempt` 同交易呼叫
   `append_notification_dispatch(conn, tenant_id=…, notification_id=…, task_id=…, attempt_id=…)`。
   JOIN 核對同租戶、任務、notification.send、DISPATCH、請求雜湊與快照歸屬，
   並以 RESULT 及 notification.channel 歷史逐欄核對收件人、渠道與來源。
   渠道綁定只證明來源，不授予發送權。缺綁定或舊快照缺欄時保留查核。
3. 新 DISPATCH 在 savepoint 暫寫後呼叫 `replay_notification`，使反向檢查可見該次事件。
   前次 UNKNOWN、受理或已送達均不得新增派送。原卡須於提交後才進行外部 I/O，
   由驗簽端寫 inbox，移除布林 notifier 與 delivered_or_accepted 判定。
   UNKNOWN 只查核，READ 不能滿足必要送達。通知失敗不重做原交易。

## 驗證紀錄

基線執行 `python -m pytest -q tests/db/full_v1_delivery/test_receipt_replay.py -k persisted_attempt_without_dispatch`，
退出 0，1 過、16 未選、0 略過。正式嘗試缺 DISPATCH，即使已有送達回執也拋出
`lacks dispatch outbox`。修正實作與測試版 `edd372187a35d24d57b32929c8c207c51e688e58`
以下兩組皆退出 0，0 敗、0 略過。後續文件提交的同版複驗記於 handoff。

- `python -m pytest -q tests/full_v1/delivery` 共 57 過，含本卡 15 個輸入拒絕案例。
- `python -m pytest -q tests/db/full_v1_delivery --tb=short --disable-warnings` 共 50 過，
  含本卡 16 個案例。隔離 PostgreSQL 16、私人 Unix socket、正式 migration 0001–0014
  及 app_role。7 個既有 jsonschema RefResolver 棄用警告。

| 驗收情境 | 實作與可重跑證據 | 結果 |
| --- | --- | --- |
| RESULT 重複或衝突 | _stream、_original；test_concurrent_retries、test_rollback_and_retry | 兩連線以 pg_blocking_pids 確認阻塞，重試同 ID，交易、憑證、必要性或路由異動拒絕 |
| DISPATCH 歸屬與來源 | append_notification_dispatch；test_wrong_binding、test_rollback_and_retry | 錯操作、快照、雜湊、嘗試、租戶或任一來源欄位皆不寫入 |
| 缺事件、回滾與程序重啟 | test_gap_then_repair_and_restart、test_rollback_and_retry、test_concurrent_retries | 缺 RESULT 或 DISPATCH 拒絕重播，補齊後新 Python 程序重試同 ID、完整重播一致，回滾重做序號連續 |
| 亂序及必要送達 | replay_notification；test_gap_then_repair_and_restart、test_optional_reminder_and_late_delivery | 錯來源與錯嘗試留待查核，READ 加 UNKNOWN 不達標，晚到送達不倒退 |

案例位於 [DB 測試](../../../tests/db/full_v1_delivery/test_notification_events.py)
與[輸入測試](../../../tests/full_v1/delivery/test_notification_events.py)。
渠道、交易及回執內容為合成資料。未發送通知、未驗真實供應商或部署。
同版獨審、hosted CI 與合併由候選流程記錄。
