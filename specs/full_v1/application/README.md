# FV1-APP 應用入口契約 v1

`services.application.Application` 是唯一 HTTP／WSGI 邊界。它只組裝既有
`WorkbenchService` 與旅客投影，不重寫 Work、批准、執行、渠道或通知狀態。
本版採 Python 標準庫 WSGI，避免在尚未完成 OSS 採用核對前另引入 web framework。
正式部署由現有 ASGI／WSGI host 掛載；`python -m services.application` 只提供合成
帳號與 PostgreSQL repository 的開發演練；它要求 `DATABASE_URL`，不能作為 production server。

## 信任邊界

- `SessionResolver` 只能由已驗證的登入或合作 credential middleware 實作。它輸出的
  `AuthenticatedContext` 是 tenant、actor、subject kind 與 capability 的唯一來源。
- body 中的 `tenant_id`、`actor`、`role`、`trusted_role`、`scope` 一律以
  `400 UNTRUSTED_CONTEXT_CLAIM` 拒絕；URL、query、模型工具參數也不會改變 context。
- 合作模型走 `/v1/partner/workbench/query`，仍須是 `subject_kind=PARTNER` 且有
  `partner:workbench:read` 及 `workbench:read`；它不取得較高角色或跨店能力。
- 旅客只走 `/v1/traveler/works/{id}` 的呼叫端已驗證投影。入口白名單只輸出
  `status`、`customer_message`、`order_ref`、`next_step`、`updated_at`，因此商家內部
  證據、成本、備註與執行嘗試不會因投影實作者疏忽而送出。

## 讀寫端點

| Method／path | capability | 行為 |
| --- | --- | --- |
| `GET /healthz` | — | 存活檢查，不含租戶資料。 |
| `GET /v1/context` | 已登入 | 回傳已驗證 context 的 tenant 與可用 capabilities。 |
| `GET /v1/works?limit=1..100&cursor=` | `workbench:read` | 工作總覽；cursor 是上一筆 work ID 的 opaque encoding。 |
| `GET /v1/workbench/home` | `workbench:read` | 與 `/v1/works` 共用同一 Workbench 投影。 |
| `GET /v1/search?q=` | `workbench:read` | 在同一 tenant 的總覽投影搜尋。 |
| `GET /v1/links/work/{id}` | `workbench:read` | 通知／搜尋／客服深連結讀取同一工作；跨店與不存在皆不揭露。 |
| `GET /v1/works/{id}/notifications` | `workbench:read` | 先驗證同一 Work，再讀取 FV1-DELIVERY 的通知中心。 |
| `GET /v1/workbench/works/{id}/status` | `workbench:read` | 讀取單一工作權威狀態。 |
| `POST /v1/workbench/works` | `workbench:write` | 交代服務改版工作，委派 `propose_service_revision`。 |
| `POST /v1/workbench/works/{id}/input` | `workbench:write` | 補齊素材／權利資料。 |
| `POST /v1/workbench/works/{id}/request-decision` | `workbench:write` | 建立綁定當前內容版本的決策。 |
| `POST /v1/workbench/works/{id}/stop` | `workbench:write` | 取消未完成工作並保留查核責任。 |
| `POST /v1/workbench/works/{id}/take-over` | `workbench:write` | 將案件與工作控制權交給目前已驗證的人員。 |
| `POST /v1/workbench/works/{id}/return-to-ai` | `workbench:write` | 重讀伺服器權威來源後交還 AI，不採信 payload 身分。 |
| `POST /v1/workbench/decisions/{id}/submit` | `workbench:write` | 使用 revision/hash 提交決策，絕不由 HTTP 層執行外部操作。 |
| `GET /v1/traveler/works/{id}` | `traveler:work:read` | 旅客安全投影。 |
| `POST /v1/partner/workbench/query` | `partner:workbench:read` | 合作渠道唯讀查詢，走相同 read boundary。 |
| `POST /v1/onboarding/commands` | `workbench:write` | 注入 FV1-ONBOARD 的命令 adapter；context 不由 payload 指定。 |
| `POST /v1/conversations/inbound` | `workbench:write` | 注入已驗證的執行結果 webhook；欄位經白名單驗證後委派 `WorkbenchService.process_inbound_event`，回覆 202 不等於外部結果完成。FV1-CHANNELS 的旅客訊息收件由其受驗證渠道 adapter 直接呼叫 `services.conversations.inbound.receive_inbound_message`，不讓商家 HTTP payload 偽造渠道身分。 |

決策建立一律呼叫 `request_decision_with_nonce`，回傳的 nonce 必須由受信任
確認流程以 `X-Approval-Nonce` 送回；提交同時傳入 session 導出的 actor、verified
actor reference 與 `Idempotency-Key`。沒有 nonce 時回 `UNVERIFIED_APPROVAL_REJECTED`，
不得退回既有六參數的直接 UPDATE 路徑。

path 採完整 segment 比對，query/body 任意巢狀出現 tenant、actor、role、scope、
subject 或 capabilities 宣告皆回 `UNTRUSTED_CONTEXT_CLAIM`。登入成功但沒有 tenant
scope 會回 `SCOPE_DENIED`；Static dev resolver 亦會拒絕過期或已撤回 token。
`return-to-ai` 的 AI owner 是組裝時注入，不接受 request payload 自稱角色。

深連結的 `expires_at` 已過期時回 `SESSION_INVALID`，且 session 撤銷後不會保留
已驗證 context。連結讀取仍先走相同 tenant work lookup，跨店與不存在工作同為
`WORK_NOT_FOUND`。

`GET /v1/works` 的 `view_state` 為 `EMPTY` 或 `READY`；個別 work 的
`WAITING_INPUT`、`WAITING_DECISION`、`WAITING_EXTERNAL`、`UNKNOWN`、`RUNNING`、
`COMPLETED`、`FAILED`／`CANCELLED` 均不被入口改寫。因而載入、空白、部分、未知、
待人和完成的業務語意仍由權威 Work 投影提供，而非前端猜測。

錯誤使用 `application/problem+json` 與 domain error envelope：含 HTTP `status`、
`code`、UUID `trace_id`、`retryable`。失效登入為 `SESSION_INVALID`；無範圍為
`SCOPE_DENIED`；失效／跨 tenant 的工作均回 `WORK_NOT_FOUND`，避免存在性洩漏。
