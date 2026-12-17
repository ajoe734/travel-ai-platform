# 保留期限跟催與逾期查核（FV1-AGENCY-DEV-2）

- 母卡：FV1-AGENCY（保留原交付與外部驗收，本卡不改）。接回位置：以 `services/agency/hold_followup.py` 的 `plan_work`／`reconcile_work`／`persist_work`／`cancel_stale` 接入母卡的喚醒與查核流程。
- 基線：#43 `services/agency/itinerary_state.py` 的 `aggregate_itinerary`，為唯一分段狀態來源，本卡不改其行為。

## 規則

| 時點（每段以自身 `hold_until`、`risk_at`） | 產生 |
| --- | --- |
| `now < risk_at` | 無；`next_wakeup` 回報下一個需重新投影的時點 |
| `risk_at <= now < hold_until` | 該段 `FOLLOWUP`（operation `agency.hold_followup`） |
| `now >= hold_until` | 該段 `CHECK`（operation `agency.hold_expiry_check`），僅查核原操作 |

- 各段獨立：四段中最早風險的段先產生跟催，其他已確認或較晚期限段不受影響。
- `contact_sent` 只寫入快照事實，`supply_confirmed` 固定為 false，不改變投影的 EXPIRED。
- 工作不執行任何外部動作（`external_side_effects=false`），實際訂位、取消、通知留母卡。

## 識別與去重

`business_key = tenant | case | work | item | 原操作 | 觀察版本 | hold_until(UTC) | kind`。`task_id` 由其決定性衍生，`request_hash` 為快照雜湊。重播與並發喚醒得到相同 key；寫入沿用 `execution_task` 的 `(tenant, operation, business_key)` 唯一約束，落敗者讀回勝者。

## 失效

觀察更新版本、期限改期、撤回、已確認或時點已過，舊 key 不再屬於 `plan_work` 結果：`reconcile_work` 列為 stale，`is_actionable` 供執行前再核對回傳 False。`cancel_stale` 只取消 `NEW`／`READY`；已被領取的在途工作不改寫，回報 `left_in_flight` 並依賴執行前核對攔截。

## 尚缺接線（未宣稱耐久執行）

- 以 `next_wakeup` 驅動 `next_run_at` 的喚醒器與 worker 領取 `agency.*` operation 的 handler 尚未存在；本卡不另建記憶體排程。
- `origins`（分段到原操作識別）由呼叫端提供，投影本身無此欄位，缺值直接拒絕。
- 查核結果寫回投影的新觀察由母卡接入。

## 驗證（未執行者明確標示）

- 單元（固定時鐘，兩段不同期限、風險前後、恰好到期、改期、撤回、重播與執行緒並發）：`tests/full_v1/agency/test_hold_followup.py`。
- 隔離 DB：`tests/db/full_v1_agency/test_hold_followup.py`（重播單筆、並發、改期取消與在途保留、租戶隔離）。
- 本 VM 無 Postgres，DB 測試**未執行**；真實供應商、部署亦未執行，交 CI。
