# FV1-DELIVERY-DEV-3 通知補送判定 v1

基線 `d365840b9d5b70fa016c497f9f358cf19e091bc9` 含 `3dab663a`、`e0725615`。
核對至 dev `a47b43d`，通知範圍無差異。依營運核心設計 12 §9、ADR 0002，
本修訂取代 notification_state.md 的 next_action 補送說明，保留原回執排序與事件契約。

## 判定及責任

正式入口為 `services/delivery/receipt_replay.py::replay_notification`。
呼叫端只提供租戶交易連線、tenant_id、notification_id。即使 inbox 自報授權也不採用。
`state.next_action` 的 PENDING、FAILED 分別為 CHECK_INITIAL_POLICY、CHECK_RESEND_POLICY。
只有 `ReplayResult.resend.target` 非空才有本次補送對象。它綁定原租戶、通知、交易、
憑證、收件人、用途、渠道、來源和最後失敗嘗試。重播同一失敗取得相同對象。
UNKNOWN 查核、ACCEPTED 等待、DELIVERED 停止。FAILED 有隔離或未關聯回執先查核。
授權不足或提醒過期時以 REVIEW_ALTERNATIVE 保留原通知、reason 與已讀政策事件 ID
供追查。取消或被替換的舊提醒不得改渠道繼續送。必要通知仍只認送達證據。

## 新增持久化契約

使用 migration 0005 的 outbox_event 與正式 append_outbox_event，無新增表。
0003 的不可變 customer_consent 本身無撤回狀態，0014 的 capability_evidence
無收件人用途，均不能單獨代表目前可送。下列為母卡須提供的可信內部事件，
由權威資料異動同交易寫入，不能從外部回執、模型參數或舊快照推定目前授權。

- 原 RESULT 增加 route，含非空 subject_id、channel_id、purpose（SERVICE 或 MARKETING）
  及 kind（NOTICE 或 REMINDER）。REMINDER 另需 slot 和正整數 revision。
  舊 RESULT 缺 route 仍可重播，不允許補送。
- 同租戶、schema_version v1、sequence 從 1 連續。aggregate_id 由
  `resend_policy._stream_id` 對下表依序排列的字串陣列做緊密 JSON 編碼後取 UUIDv5
  （NAMESPACE_URL）。以資料列 resource_revision 正整數最大值為準，重複同版合併，
  衝突、缺漏或範圍不符停止。渠道識別不得換綁其他收件人或來源。
- 綁定欄位為 subject_id、channel_id 及 DISPATCH 的 connector_account_id、
  environment、producer。GRANTED、ACTIVE 都需附帶含時區的 expires_at，
  以資料庫時鐘判定。ACTIVE 由渠道權威端核實帳號、可達性與營運狀態後提供。

| aggregate_type | 識別欄位順序 | event_type 與 payload |
| --- | --- | --- |
| notification.consent | subject_id, channel_id, purpose | GRANTED 或 WITHDRAWN，含綁定欄位及用途 |
| notification.channel | channel_id | ACTIVE 或 INVALID，含綁定欄位 |
| notification.reminder | transaction_id, slot | 沿用 current_reminder 的 SCHEDULED、RESCHEDULED、CANCELLED。payload 含 transaction_id、purpose（slot），排程另含 notification_id、due_at |

## FV1-DELIVERY 接回

母卡在 `services/fulfillment/service.py::send_notification` 接回權威事件、派送和 Work
完成條件。正式執行須在訂單與政策鎖定範圍內重新讀取，核對排程到期、執行授權與
穩定 business_key，依通知和失敗嘗試去重並落盤下一次 DISPATCH。唯讀判定不保留
執行權，不能跨交易快取。此卡沒有建立交易、憑證、派送、替代工單或完成證據。

## 驗證紀錄

| 觸發情境 | 依據與案例 | 結果 |
| --- | --- | --- |
| 撤權後缺最新授權 | 在基線用 python3 呼叫 project_notification，依序傳 RESULT、DISPATCH、FAILED，斷言 next_action != "RESEND_NOTIFICATION" | 舊版回傳 RESEND_NOTIFICATION，退出 1。ae4a0ca 改為 CHECK_RESEND_POLICY，test_resend_issued_voucher_and_late_failure 通過 |
| 原結果與查核 | resend_policy._decide_resend，test_failed_only_original_and_separate_consent、test_no_retry | 僅確定失敗可取得原交易與憑證，未知或已送達無對象 |
| 用途與渠道 | _history、_active，test_newer_denial_survives_late_grant、test_invalid_channel | 撤回、過期、缺件、跨範圍均禁止 |
| 取消與改期 | current_reminder、test_reminder_requires_current_identity_and_revision | 亂序重播只接受最新同版同通知 |
| 隔離與重啟 | tests/db/full_v1_delivery/test_resend_policy.py 的 test_reconnect_and_tenant_isolation、test_obsolete_reminder | 核對重連、跨租戶、撤權、失效、取消、改期、未送達及唯讀 |

實作版 `391f53ced31f0b05a1618e7e9ec65c021be086f8`，後續僅補本紀錄。
本機 `python3 -m pytest tests/full_v1/delivery -q` 39 通過（合成外部資料）、
`python3 scripts/validate_repository.py` 通過，退出均為 0。
`python3 -m pytest tests/db/full_v1_delivery -q` 本機無 DSN，退出 0、21 跳過。
[隔離 PostgreSQL 16 正式 migration 與 repository](https://github.com/ajoe734/travel-ai-platform/actions/runs/50081197642/job/154402124831)
執行 `pytest tests/db -v` 退出 0，178 通過、9 警告，含上述四個新案例。
最終候選 SHA、PR 與同版 CI 見本卡 handoff 及 GitHub checks。未執行真實渠道或上線驗收。

### PR #80 整合重驗

依 [#83 解阻決議](../../../support/unblock/FV1-DELIVERY-DEV-3/FV1-DELIVERY-DEV-3-UNBLOCK-PLANNING-DECISION.md)
保留 `c7590004`。其 [PR 資料庫檢查](https://github.com/ajoe734/travel-ai-platform/actions/runs/50081549380/job/154403379550)
通知 21 項通過，整體 219 通過、1 失敗（exit 1）。失敗在還原演練
`seed_synthetic_operations` 仍沿用舊接單參數，由 #88 修復。
`fdf82e4e` 合併含 #88 的 dev `18292ac8`，通知程式與測試未變。
以 /tmp/fvenv/bin/python 執行 `-m pytest tests/full_v1/delivery tests/full_v1/ops/test_recovery_quote_contract.py -q`
共 46 通過、0 略過，repository validation 及 git diff --check 均 exit 0。
本次僅追加重驗紀錄，最終同版 push 與 PR 的隔離 PostgreSQL 結果見 #80 checks 及本卡交接。
