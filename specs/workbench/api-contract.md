# 工作台的服務改版契約

2026-12-27 修訂，接續 ENG-06 與 Full V1 基準 `32a9357c`。原型的模擬伺服器只用於歷史互動測試。
現行端點、登入範圍與錯誤格式以 [Full V1 應用契約](../full_v1/application/README.md#讀寫端點) 為準。
`services/application/http.py` 從已驗證的 session 取得租戶和操作者，呼叫
`services/workbench/service.py` 的 `WorkbenchService`。請求不可自行宣告 `tenant_id`、`actor` 或權限。

## 交代、補件與決策

| 方法 | 商家提供 | 結果與拒絕條件 |
|---|---|---|
| `propose_service_revision` | `case_id`、`due_at`、`merchant_text`、`fields` | 建立 `WAITING_INPUT` 工作。`fields.content` 須逐字保留商家原文。素材、放棄與權利確認只在補件時提供。 |
| `submit_missing_input` | `asset_ref`、`asset_waived`、`rights_confirmed` 依下列規則組合 | 僅限 `WAITING_INPUT`。成功後重讀 `get_home_view` 的 `missing_fields`。無效補件回 422 `INVALID_SERVICE_REVISION_FIELD`，保留原草稿、工作版本與缺件。 |
| `request_decision_with_nonce` | `expires_at` | 仍缺件回 `MISSING_REQUIRED_INPUT`。通過後進入 `WAITING_DECISION`，回傳 `work`、`decision` 與 `approval_nonce_id`。 |
| `submit_decision` | `selected_option_id`、`if_match_revision`、`if_match_payload_hash`，另帶 `X-Approval-Nonce` 及 `Idempotency-Key` | 核對決策、有效期限、版本及完整內容。核准後建立執行任務，工作進入 `RUNNING`。延後則取消本次工作。 |

1. 提供素材時，`asset_ref` 必須是含非空白字元的字串。更換引用即重置舊權利確認。
   可於同次送出 `rights_confirmed=true`，也可在已有素材的草稿單獨確認。
2. 商家明確選擇免附素材時送出 `asset_waived=true`，不得同時附素材。移除舊引用並清除舊權利確認。
3. 兩個旗標只接受布林值。字串、數字與空值一律拒絕。空請求、無素材就單獨確認也拒絕。
   發起決策前以 [服務改版 schema](service-revision.schema.json) 核對完整內容。

## 執行及進度

- `get_work_status` 和 `get_home_view` 從同一工作讀回狀態。跨租戶與查無工作均回 `WORK_NOT_FOUND`。
- `stop_work` 停止尚未送出的任務，已送出部分仍須查核。`take_over` 同時移轉回覆及操作權。`return_to_ai` 交還前重讀來源並保留人工成果。
- `run_worker_tick` 委派 `ExecutionWorker.tick_work` 驗證授權並派送或查核。`process_inbound_event` 處理去重及序列，`check_overdue_deadlines` 處理逾期升級。渠道讀回已核准版本且對應任務完成後，才計入完成證據。
- `simulate_channel_review_result` 只供模擬。實際渠道進度來自受驗證的回傳或排程查核。
