# FV1-DELIVERY-DEV 通知判定 v1

基線為 dev `06d487cb9944cb23a52bc35e0ec949a3c37529d0`。依據
`docs/architecture/travel-ai-operating-heart/` 的 09 §2、12 §9、13 UI-23、14 V1-AT-014／024
與 ADR 0002。此版新增純投影，沒有資料庫、排程、發送或交易操作。

## FV1-DELIVERY 接回位置

原卡在 `services/fulfillment/service.py::send_notification` 保留通知專屬
ExecutionTask、穩定 business_key、租約及每次 DISPATCH 的 ExecutionAttempt。
替換現有 `delivered = notifier()`、布林 DONE／FAILED 分支與必要通知的
`delivered_or_accepted` 條件，統一使用 `services/delivery/notification_state.py`
的判定。既有測試 `tests/db/test_fulfillment_workflow.py` 也須在接回時驗證新路徑。
本卡未修改原卡或正式呼叫端。

沿用 `db/migrations/0005_idempotency_outbox_inbox.up.sql` 及
`db/repository/outbox_inbox_repository.py`。業務異動同交易呼叫
`append_outbox_event`，保存 event id、schema_version、correlation_id、causation_id
與 aggregate sequence。渠道驗證後經 `record_inbound_event` 按 tenant、帳號、
環境、producer、source_event_id 去重，異內容隔離。將已驗證的 inbox 記錄 id
作為 receipt_id。由正式關聯查得通知與嘗試歸屬，不能信任外部自報的 tenant。
只輸入已解碼的 v1 領域事件，按持久化 sequence 重播，渠道回執可亂序，
未關聯到已記錄嘗試的回執留待查核。衝突或越界拋出 ValueError，停止套用。

## 事件與判定

`project_notification(events, tenant_id=..., notification_id=...)` 要求每筆含相同
tenant_id、notification_id 和下列 event_type。識別與參照為非空字串。

| event_type | 欄位及行為 |
| --- | --- |
| RESULT | 首筆由正式交易結果提供 transaction_id、不可變版本的 voucher_ref、布林 required。只引用原憑證，禁止在後續嘗試覆寫。 |
| DISPATCH | attempt_id 在發送前落盤。重播同一嘗試無作用，首次或確定失敗後才可新增。無結果視為 UNKNOWN。 |
| UNKNOWN、ACCEPTED、FAILED、DELIVERED | attempt_id、receipt_id。相同回執只計一次。同次嘗試按左至右提高證據等級，FAILED 限已確認未送達。任一次送達即保留，否則看最後發送的嘗試。 |
| READ | 只設 read，不能提供送達證據。 |

next_action 僅表示通知下一步。PENDING 可首次通知，UNKNOWN 只查核，
ACCEPTED 等待回執，FAILED 可補送原結果，DELIVERED 無動作。
requirement_met 只表示此通知是否解除完成限制，Work 仍需驗證其他完成條件。
執行層另驗租戶、授權、用途、聯絡偏好與渠道可用性。

`current_reminder(events, tenant_id=..., transaction_id=..., purpose=...)`
以這三欄限定單一提醒用途。正式訂單異動提供正整數 resource_revision、
event_type。SCHEDULED／RESCHEDULED 另帶新 notification_id 及已依訂單時區
換算的 due_at。CANCELLED 保留取消版本。只取最高版本，同版相同內容合併，
同版衝突或跨版沿用識別拒絕。發送和補送前均須在正式訂單鎖定範圍內重查，
僅當回傳的提醒識別符合待送通知才可繼續。無提醒或已被替換即停止舊提醒，
歷史回執仍歸原通知。

## 驗收紀錄

基線無此投影，屬新功能，無舊候選退修。下表測試位於
`tests/full_v1/delivery/test_notification_state.py`，直接使用正式函式，
合成資料僅替代交易來源、渠道與保存媒介。

| 驗收情境 | 實作及回歸 | 結果與限制 |
| --- | --- | --- |
| 已出票失敗補送 | project_notification、test_resend_issued_voucher_and_late_failure | 原識別與憑證一致，只產生補送判定。最小案例 bc522abaa2c40b40bee73039956dfd5591fc8625 通過 1 項。 |
| 重複、亂序、租戶隔離 | attempts、receipts、test_late_proof_for_first_attempt_outweighs_failed_resend、test_reject_unbound_or_conflicting_evidence | 晚到失敗不倒退，跨域及衝突拒絕。 |
| 重建、未知、必要通知 | replay、test_read_is_not_delivery_and_no_blind_retry | JSON 往返一致，未知禁止補送，受理或已讀仍未滿足必要條件。 |
| 取消、改期 | current_reminder、test_replace_and_cancel_even_after_stale_replay、test_reject_ambiguous_or_foreign_reminder | 舊事件重播不復活，改期只保留新提醒。 |
| 同版 CI 與 Claude 獨審 | 由 FV1-DELIVERY-DEV handoff 鎖定 SHA 並追蹤 | 待執行。原卡另驗 PostgreSQL 重啟、正式執行器及渠道送達。本卡未發送真實通知。 |

程式與測試版本 `e8d58ff4e737ecaa233c6e4d69957474bcd935c7`。
在 Python 3.12 暫存虛擬環境重跑下列命令，候選完整 SHA 及結果另見同卡 handoff。

- `python3 -m pytest tests/full_v1/delivery/test_notification_state.py -v`，23 項通過，退出碼 0。
- `python3 scripts/validate_repository.py`，靜態檢查通過，退出碼 0。
