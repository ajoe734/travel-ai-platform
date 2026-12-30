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
4. `POST /v1/workbench/works` 由商家登入上下文提供據點和員工身分，需具備 `workbench:write`。
   寫入交易內重驗同店有效 OPERATOR 或 MANAGER、既有 OPEN 案件與回覆租約。此 HTTP 路徑
   不接受客端補綁租約。跨店、不存在、已封存、需回覆租約或權限不足均回 `403 SCOPE_DENIED`。
   案件 UUID 無效回 `400 INVALID_REQUEST`。`due_at` 須為含時區的 RFC 3339 時間，
   且晚於請求及資料庫寫入時鐘，缺時區或期限已到回 `422 INVALID_SERVICE_REVISION_FIELD`。

## 重新核對既有決定

`POST /v1/workbench/works/{work_id}/request-decision` 沿用同一條命令。登入員工須有
`workbench:read` 與 `workbench:write`。首次送審只帶 `expires_at`，服務改版須在
`WAITING_INPUT` 且已補齊素材或明確選擇免附。期限須含時區且晚於現在。

重整後，`WAITING_DECISION` 工作只提供唯讀摘要。商家選擇重新核對時，呼叫同一個 POST，
帶回目前摘要的 `decision_id`、`if_match_revision`、`if_match_payload_hash` 與原有的 `expires_at`。
欄位缺漏拒絕請求。租戶、員工、案件回覆租約、工作與待決定引用、版本、內容或期限不符時
不發行確認。符合時保留原工作、決定與期限，回傳相同格式的預覽與這次的確認 nonce。

確認沿用授權儲存的員工範圍與一次性紀錄。不在工作讀取、清單、前端草稿或公開狀態提供 nonce。
核准與暫不核准都必須核對同一員工、同一決定版本及完整內容。重新核對不會提交決定、
新增工作或產生發布任務，必須再由商家明確選擇。已處理或過期的決定不能重新確認。

## 執行及進度

- `GET /v1/workbench/home` 對兼具 `workbench:read`、`workbench:write` 的商家員工額外回傳
  `available_cases`。每筆只有 `case_id` 和 `label`。同店的 OPERATOR 或 MANAGER 可選擇
  OPEN 且沒有 Thread 回覆租約的既有案件，包含尚未有工作的案件，標籤取自下一步摘要或案件種類。
  沒有合適案件回空陣列，純讀取者沒有此欄位。成員失效、角色不符或未配置據點角色時，不授予提案權。
- `get_work_status` 和 `get_home_view` 共用工作識別、類型、案件識別、目標及目前狀態。跨租戶與查無工作均回 `WORK_NOT_FOUND`。
- 有來源時顯示 `revision`、`updated_at`。等待補件的摘要可含 `input_due_at`，決定期限取自
  `decision_card.expires_at`。服務改版詳情的 `completion_conditions` 是工作完成條件的說明清單，
  達成與否須另核對 `completion_record` 和 `completion_evidence`。
- 受管案件透過 `read_trace` 驗證 `work.trace` 後才查任務和控制。`segments` 與 `notifications`
  逐筆顯示狀態及證據，`threads` 只列另有 `timeline` 讀權的對話，開啟時仍須重驗。
- 服務改版仍缺權利確認時，詳情的 `waiting_input.asset_ref` 顯示待確認的素材。決策預覽的 `decision_card` 只顯示同店、同工作、同引用且仍待決定的服務改版。重讀不發行或回傳確認 nonce。
- 合作渠道列表只投影工作識別、狀態與來源已允許顯示的目標，不傳送商家決策、素材、案件識別或內部執行紀錄。
- `GET /v1/workbench/works/{id}/status` 和工作深連結回傳 `available_actions`、`stop_requested`、`reconcile`（目前待查的分項 ID 清單）與 `publication_tasks`。每個發布分項有 `task_id`、`channel`、`operation`、`status`。同店 OPERATOR、MANAGER 才能讀取已核對發布單、目標摘要及排程的分項 `schedule`，包含 `control`、`schedule_state`、`due_at`、`sequence`、`reconcile`（布林值）和 `available_actions`。具備 `work.trace` 權限時另投影 `rule`（核准週期、來源、時區與最近結果），具備 `publication.report_manual` 時對唯讀渠道提供 `manual` 與 `REPORT_MANUAL`。人工回報只在授權分項揭露，不列為 `completion_evidence`。
- `POST /v1/workbench/works/{id}/schedule` 接受 `task_id`、`command`、`expected_control`、`expected_sequence`。同店 MANAGER 須有工作讀寫權，可在 ACTIVE、PAUSED 之間切換或停止為 STOPPED，過期後僅可停止，已停止不可重開。`REPORT_MANUAL` 另須 `evidence_ref`（不含 `://`）與 `if_match_version`，開放給具備 `work.trace` 與 `publication.report_manual` 的同店 OPERATOR／MANAGER。跨工作、版本過時或不可執行回 409，須重讀。
- `POST /v1/workbench/works/{id}/stop` 僅接受非空白 `reason`，依工作 `available_actions` 中的 `stop` 顯示。具工作讀寫權的 MANAGER 可停止工作，OPERATOR 僅可停止自己交代且無正式排程的工作。重複停止沿用原停止紀錄，回傳 `cancelled`、`reconcile` 及 `work`。停止只取消尚未送出的任務，已送出部分沿原交易查核，重讀時依當下進度更新待查清單。
- `take_over` 同時移轉回覆及操作權。`return_to_ai` 交還前重讀來源並保留人工成果。
- `run_worker_tick` 委派 `ExecutionWorker.tick_work` 驗證授權並派送或查核。`process_inbound_event` 處理去重及序列，`check_overdue_deadlines` 處理逾期升級。渠道讀回已核准版本且對應任務完成後，才計入完成證據。
- 測試直接在合成渠道以 `advance_review` 推進審核，工作台不提供模擬結果的命令。實際渠道進度來自受驗證的回傳或排程查核。
