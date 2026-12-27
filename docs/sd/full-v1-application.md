# Full V1 應用入口（FV1-APP）

基線為 `origin/dev` 的 ENG-06 Workbench、FV1-ONBOARD、FV1-EXECUTION、FV1-CHANNELS
與 FV1-DELIVERY。這一層只處理經驗證的 HTTP context、互動資料契約與入口一致性；不
指定 Google 視覺、頁面布局或前端元件。

## 組裝與範圍

`services/application/http.py::Application` 是單一 WSGI application。啟動端
`python -m services.application --port 8080` 可用 `dev-merchant`、`dev-partner`、
`dev-traveler`、`dev-no-scope` 合成 opaque token 演練實際 HTTP 路由與真正
`WorkbenchService` 命令；它要求 `DATABASE_URL` 並組裝 `PostgresWorkbenchRepository`、
`Onboarding`／`StoreSession`、經驗證渠道 adapter 的耐久收件（FV1-CHANNELS；執行結果 webhook
仍委派 `WorkbenchService.process_inbound_event`）、
FV1-DELIVERY `notification_center` 與旅客安全投影。它不是假的前端，也不是 production
持久化宣告；實際資料庫仍必須先由受管部署建立合成帳號的 membership 與資料。正式組裝
由登入 middleware 的 `SessionResolver` 與既有受管 HTTP host 提供。

Work 的建立、補件、決策與決策提交都直接委派 ENG-06 的正式 service method。批准後
僅建立耐久任務，外部 I/O 仍由 FV1-EXECUTION worker 及各領域服務處理；不新增「立即
執行」按鈕或由模型參數觸發 side effect。

## 一致讀取與錯誤處置

總覽、搜尋、通知深連結和工作詳情都從同一 tenant 的 `get_home_view`／
`get_work_status` 取得資料。cursor 限 1–100，無資料為 `EMPTY`。同一工作由不同
入口開啟時保留同一 `work_id`、狀態、等待原因、渠道結果與完成證據；連結過期、撤權、
登入失效或無範圍不會改用另一店資料，改回 problem envelope 和安全接續。

旅客投影由呼叫端先驗證訂單／案件關聯，入口再採欄位白名單，排除內部成本、供應商
底價、員工備註、完整 evidence 與 attempts。合作模型只有已驗證 partner credential
和明確 capability 時才能查詢，且使用和自有助理相同的 tenant read boundary。

完整 route、capability 與 payload 契約見
[FV1 application contract](../../specs/full_v1/application/README.md)。

## 驗收與證據

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、結果與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| AOH-03、05、08；UI-01、03、11、12、23；V1-AT-003、043、047、051 | `Application`、`StaticSessionResolver`；既有 `WorkbenchService` | 舊版僅有假定 REST 契約、沒有可呼叫 HTTP app → 新入口從驗證 session 導出 context，總覽／搜尋／深連結共用 work ID | `PYTHONPATH=/tmp/fv1-app-pytest:$PYTHONPATH python3 -m pytest -q tests/full_v1/application tests/full_v1_application_views --tb=short`：21 passed；同一路由無框架 probe 亦通過 | 未啟動受限 VM 的 server、瀏覽器與 PG；由 hosted workflow 驗證 |
| 合作模型與自有入口同一授權邊界 | `_body` 拒絕 context claims、partner route capability gate | 舊版無 HTTP boundary → body 指定 tenant／角色拒絕；merchant 不能呼叫 partner route | 同上測試的 `test_request_context_cannot_escalate_tenant_role_or_partner_scope` 通過 | 正式 OIDC／合作 credential middleware 由部署組裝提供 |
| 旅客不揭露內部資料；登入失效與深連結 | traveler 白名單、`_context`、`WorkbenchError` 映射 | 舊版無入口 → 旅客投影移除 internal fields；失效／跨 tenant 使用 problem envelope | 同上測試的 `test_expired_or_cross_tenant_links_do_not_disclose_work_and_use_problem_envelope`、`test_traveler_projection_cannot_expose_merchant_internal_fields` 通過 | 真實旅客 identity proof、通知 delivery、瀏覽器與真實供應商未驗 |
| F1：入口漏接導入、收件、接手、通知與 PG 組裝 | `Application` 新增 `onboarding_command`、`inbound_event`、`notification_center` adapters；`stop`／`take-over`／`return-to-ai` routes；`__main__.create_dev_application` 改為 `PostgresWorkbenchRepository` | 舊 SHA `aac9600` 沒有 adapters、接手／停止 routes，且直接 import `tests.*.InMemoryWorkbenchRepository` → 新版 `test_injected_onboarding_inbound_and_notification_services_keep_context_server_side` 呼叫正式 HTTP boundary 並證明 context 由 server side 傳入 | `/tmp/fv1app6env/bin/python -m pytest -q tests/full_v1/application/test_http_entrypoint.py --tb=short`：10 passed；`python3 -m py_compile services/application/http.py services/application/__main__.py`：exit 0 | DB application regression 尚需 hosted PostgreSQL；本 VM 未設定 `DATABASE_URL`，且不可啟動產品 server |
| F2：HTTP 決策不可繞過 FV1-AUTH；主體／授權錯誤隔離 | `request-decision` 改呼叫 `request_decision_with_nonce`；submit 傳入 session actor、verified ref、nonce、idempotency key；捕捉 `AuthorizationError` 與 `PermissionError`，merchant routes 鎖定 subject | 舊 SHA submit 呼叫 legacy 六參數路徑、partner 可讀 `/v1/works` → 新版無 nonce 得 `UNVERIFIED_APPROVAL_REJECTED`、帶 nonce 到 `RUNNING`、partner 得 `SCOPE_DENIED` | 同上 `test_decision_http_path_uses_nonce_actor_and_idempotency_boundary`、`test_health_context_and_subject_boundaries_are_explicit`：pass | nonce 最終消耗／ApprovalRecord 的 PG 驗證待 hosted DB |
| F3：搜尋、過期／撤權與無範圍 | 搜尋在完整同 tenant 投影過濾後再 cursor 分頁；`StaticSessionResolver` 檢查 expiry/revoke；`AuthenticatedContext.tenant_id` 可為 None 並明確拒絕 scope | 舊 SHA 搜尋硬截 100，dev token 無過期／撤權，無法表達 no scope → 新版失效／撤權是 `SESSION_INVALID`、no scope 是 `SCOPE_DENIED` | 同上 `test_expired_revoked_and_no_scope_sessions_are_not_fallbacks`：pass | 通知簽章／delivery receipt 由 FV1-DELIVERY adapter 與 hosted DB 驗證，沒有宣稱已完成 |
| F4：嚴格路由、不可信 context、body／例外邊界 | `_segments` 精確比對；遞迴 `_untrusted`；`_body` 檢查 stream、長度和上限；僅預期 parse 例外映射 400 | 舊 SHA extra path 誤匹配且 nested/query tenant 被接受 → 新版 extra path 404、nested/query claim 400；非法 CONTENT_LENGTH 為 problem envelope | 同上 `test_strict_paths_and_nested_or_query_context_claims_are_rejected`、`test_input_status_stop_and_malformed_body_have_problem_semantics`：pass | registry 尚未新增 APP 專用碼；沿用既有 application contract 的 `INVALID_REQUEST` 等碼，需跨 scope registry owner 核對 |
| F5：HTTP 回歸與檢查證據 | `tests/full_v1/application/test_http_entrypoint.py` 從 4 增至 10 tests，覆蓋 health/context、subject、nonce、input/status/stop、adapter、過期／撤權、strict route、nested/query claim | 舊候選僅 4 cases → 新候選 10 cases 全數通過 | 同上：10 passed, 20 warnings（既有 jsonschema deprecation）；`git diff --check`：exit 0 | 未執行本機 PG／server／browser；沒有將 scoped test 冒稱為外部驗收 |
| F1（第 3 輪）：dev 組裝實際上游 adapters | `__main__.create_dev_application` | 舊版 adapters 全為 `None`、無 traveler/no-scope 身分 → 新版建立 PostgreSQL workbench、Onboarding、inbound、delivery、traveler 與 source adapters | `test_dev_application_requires_database_and_wires_real_adapters`；本機執行結果見本候選 handoff | 本 VM 無 `DATABASE_URL`，不啟動 server；hosted PG 須驗證實際 membership/schema |
| F3（第 3 輪）：深連結效期、撤權、跨店 | `Application._dispatch` link route；`StaticSessionResolver` | 過期 query link 曾讀取 work → 現在 `SESSION_INVALID`；撤權後 session 為 `SESSION_INVALID`；異店實存 work 為 `WORK_NOT_FOUND` | `test_deep_link_expiry_revocation_and_cross_tenant_reads_are_isolated` | 僅模擬 session；正式 OIDC／通知簽章由 hosted 組裝驗證 |
| F4（第 3 輪）：partner q、命令欄位與路由表 | `_rows`、`_required`、`_timestamp`；application contract | partner q 曾列出所有項目，缺欄／非法時間會拋例外 → 依 objective 過濾，皆回 `400 INVALID_REQUEST`；README 補 4 routes | `test_partner_query_filters_q_and_pages`、`test_command_required_fields_and_times_are_invalid_request` | 無 |
| F5（第 3 輪）：PG Application 整合 | `tests/db/full_v1_application/` | 原先沒有 Application + PostgreSQL route 測試 → 本候選新增 hosted-only 整合 test（RLS／nonce／ApprovalRecord 路徑） | 本 VM 未設 `DATABASE_URL`，因此未執行；不可啟動產品 server | hosted CI 提供 admin/app DSN 後執行，不能以 in-memory nonce 代替 |
| F1（第 4 輪）：旅客越權與 adapter 輸入例外 | `__main__.traveler_work`（現行改由 `services/application/traveler.py:project_work`／`TravelerWork` 與 `__main__.py:authorize_traveler` 承接）改經 `repository.get_work` 驗證 `principal == context.actor` 與 CUSTOMER；`InvalidApplicationRequest`、onboarding／webhook adapter 與 proposal fields 邊界 | 舊候選以 `get_work_status` 直接讀商家 SERVICE_REVISION work，且 `fields="bad"`、adapter `ValueError` 可逸出為 500 → 商家 work 對 dev traveler 為 `404 WORK_NOT_FOUND`；錯誤輸入皆為 `400 INVALID_REQUEST` | `/tmp/fv1app6env/bin/python -m pytest -q tests/full_v1/application/test_http_entrypoint.py --tb=short`：24 passed；`test_dev_traveler_projection_requires_matching_customer_principal`、`test_proposal_fields_must_be_object_not_an_internal_attribute_error`、`test_adapter_validation_errors_are_problem_responses_without_global_valueerror_masking` | 上游渠道 middleware 仍須先驗證來源後才呼叫耐久 FV1-CHANNELS receipt；本入口不將 payload 身分視為可信 context |
| F5（第 4 輪）：seed、HTTP 完整決策與非 DB 路由回歸 | `tests/db/full_v1_application/test_application_postgres.py`、`tests/full_v1/application/test_http_entrypoint.py` | 舊 PG test 錯把 seed 的 RUNNING work 斷言 `EMPTY`，且只讀三個 GET；新版斷言 north READY／south 不可見，另建無 work tenant 為 EMPTY，走 HTTP create→input→decision→submit，偽 nonce 403、真 nonce 後核對 `approval_record`／`execution_authorization`。非 DB 補 home、101 筆 cursor 搜尋、take-over/return-to-ai、adapter 缺席 422 與六種狀態 | 本機 HTTP：同上 24 passed；`python3 -m py_compile services/application/http.py services/application/__main__.py tests/full_v1/application/test_http_entrypoint.py tests/db/full_v1_application/test_application_postgres.py`：exit 0；PG case 為 hosted-only、未在本 VM 執行 | 本 VM 沒有 `DATABASE_URL`，不可啟動產品 server；需 hosted `pytest tests/db -v` 實跑 PostgreSQL assertion |
| F5（第 5 輪）：PG RLS login 與 service revision schema | `test_application_postgres_context_and_rls_work_read` 以 app DSN 查 `SELECT session_user` 後建立 `store_membership.login_role`；`_proposal` 的 `channels` | 舊候選 `292a17e` 將 membership 寫成 NOLOGIN 群組 `app_role`，與正式 migration `own_membership` 的 `login_role = session_user` 不符，RLS 導致入口回 `403 SCOPE_DENIED`；另以 `OTA` 觸發 service-revision enum `422`。新版寫入真實登入角色並明確斷言 `200/EMPTY`，且以有效的 `WEB` 渠道走 nonce→auth record 路徑 | 最小 HTTP probe：`POST /v1/workbench/works` 搭配 `_proposal` 回 `201`；`/tmp/fv1app6env/bin/python -m pytest -q tests/full_v1/application tests/full_v1_application_views --tb=short`、`python3 scripts/validate_repository.py`、`python3 scripts/full_v1_inventory.py` 與 `py_compile` 本輪重跑；正式 PG 由 hosted `db-repository-tests` 驗證 | 本 VM 沒有 `DATABASE_URL` 且禁止啟動 PostgreSQL／產品服務，因此不能在此執行 PG case；不得把本機 probe 當作 PG 通過 |

靜態驗證與測試分開報告；不得把 WSGI route 測試視為 PostgreSQL、瀏覽器、電話、渠道
或上線驗收。

## FV1-INTEGRATE-THREAD 共用對話入口 v1.1

延伸 FV1-APP、FV1-INTEGRATE、ENG-06 與 AOH-03／05／06。以
`7f3e3e76c8aa776c14d2815ba696a783f33bc141` 開工，保留 #27 草稿與結案歷史。
規劃依據為 `20d55580c830a55f6616b92825ba7850fe0ca8d8` 第 18 章、UCV-05 至 10
與該版 ADR 0007–0009。收件以目前 [ADR 0007](../adr/0007-canonical-inbound-conversation-projection.md)
的一份 capture、同交易投影、提交後 ACK 為準。沿用既有框架與依賴，沒有新增 OSS。
F01–F12、V1-AT-013 至 019、028 至 035、UCV-AT-001 至 012 仍須逐項驗收。

### 受管組裝

- [HTTP 契約](../../specs/full_v1/application/README.md) 的商家入口使用
  `services.application.threads.create_application`。host 為登入者提供 actor 相符的
  PostgresWorkbenchRepository 與已核准的正式 connector。SessionResolver 每次驗證登入、
  有效期、撤權與據點。需要交還時另注入該店的 ai_owner 和 source_reader。
  `ThreadRuntime.connect` 每次提供獨立閒置 app_role 連線。
- `authorize(conn, context, resource_id, action)` 重新核對主線和涵蓋的案件，
  work.trace 使用工作 ID。只接受明確 True。正式 `provider_allowed` 必須依據點、
  帳號、操作、版本與當前能力證據檢查技術支援、有效授權、商家同意和營運可用性。
  目錄缺件、環境不符或失效時拒絕。不得把模型參數當作目錄輸出。
- `channels` 解析 SignedTextRoute 或已驗證來源的 adapter。後者由 _Ingress
  在同一交易檢查 Session、帳號及主線，再經 receive_inbound_message 與
  project_inbound_event 寫入。僅允許既有的可信繫結。原生媒體仍交 TravelGateway。
  `voice` 供應同一 session 的 gateway 和目的地，轉接接通只認 PG 的可信證據。
- `evidence` 每次提供保存、同意、錄音與可見狀態，正式缺件時停用投影。
  `claims` 查詢認領、接通及來源憑據，`replies` 提供 adapter、owner_revision、
  opt_in 與同交易的 enqueue。真人回覆從已驗簽收件重讀對象。認領回覆權後，
  Work 執行權仍須經 take-over，交還經 release 與 return-to-ai 重讀人工更新。
- `turns` 依已核對的 thread 與 session 提供 agent.run_turn 的 read、model、
  holder 及既有領域 worker 組裝。read 必須於每次交易重建 View，售後另供獨立連線。
  quote_request 提供指定價格及容量來源，KnowledgeRoute 以原 StoreSession 重驗來源並
  寫入引用。其 `judge_evidence` 注入 EvidenceJudge，須設定已核准的 client、模型與 `timeout_seconds`。
  只有 FOUND 會寫入 AI_RESPONSE，且只附支持答案的引用。NO_ANSWER、CONFLICT、UNKNOWN 如實回傳狀態，
  不寫入主線，判定方式見[知識工具契約](../../specs/full_v1/source_context/knowledge.md#結果及引用)。可選的 delivery 在同交易寫入 AI_RESPONSE 並回傳固定嘗試識別與傳輸函式，
  submit_customer_reply 在交易外投遞，查核沿用同一 attempt。未綁定外部投遞的回覆
  不會標為已送達。操作復原見[開發驗證](../operations/full-v1-dev.md)。

### 修復與驗證紀錄

下列是開發檢查點。最終同版命令、退出碼、完整 SHA、CI run 與差異以本卡 PR 為準。
HTTP 測試在程序內呼叫實際 WSGI，PG 在 hosted Ubuntu 的 PostgreSQL 16 執行。

| 驗收或觸發情境 | 來源與位置 | 重現與修正 | 命令及證據 | 限制 |
| --- | --- | --- | --- | --- |
| application_path | Application、ThreadRuntime、test_thread_http.py、test_thread_knowledge.py | 開工版缺入口，3 個狀態測試失敗。改接收件、工具、引用、投遞與工作台 | python3 -m pytest tests/full_v1/application -q，修正後 exit 0。[PG](https://github.com/ajoe734/travel-ai-platform/actions/runs/50825181143) 五項新案例通過 | 模型、登入、引擎、供應商為合成邊界 |
| channel_continuity | run_thread_worker（現行改由 `Application.run_worker(..., operation="turn")` 承接）、read_tool_receipts、RemedyRuntime | LINE 與電話讀同一來源事件。改期逾時後一次 submit、一次原鍵 lookup，重連不再派送 | 同上 hosted pytest tests/db -v，exit 0。後續斷線與完整交還見候選 PR | 未撥真實電話，未送真實訂單 |
| environment_isolation | dispatch、ViewerAccess、submit_customer_reply | [舊版](https://github.com/ajoe734/travel-ai-platform/actions/runs/50823487310) 簽章拒絕誤回 503。分開處理權限與傳輸例外。[後續](https://github.com/ajoe734/travel-ai-platform/actions/runs/50824373346) 發現投影必須具名呼叫，測試須為實際投遞 actor 建立會員資格 | 兩次 PG exit 1。修正後 e2988df234f607a8b60bf3a315232b9bea30e07d 的 50825181143 為 1251 passed、1 xfailed、exit 0 | test_history_receipt_gap 為既有預期失敗，真實媒體與同意證據待 VOICE-E2E-TRAVEL-01 |

[PR #406 退修](https://github.com/ajoe734/travel-ai-platform/pull/406#issuecomment-7916642731)基線為
`6ea5885376c580c405111ecb1e508eb916a192ab`。以下記錄各修復前的窄測與修復位置。
最終候選 SHA、完整命令與 hosted 結果沿用該 PR 的驗證紀錄。

| Finding／驗收 | 正式呼叫與修改位置 | 修正前 → 修正後 | 回歸證據 | 限制 |
| --- | --- | --- | --- | --- |
| F1 application_path | WSGI → threads.dispatch | 3 種請求與範圍錯誤均誤回 409 → 分別回 400、400、403，一般衝突維持 409 | test_threads.py -k inbound，3 failed → 4 passed | 模擬渠道例外 |
| F2 channel_continuity | ThreadRuntime.project → read_transfer_connection_evidence | 同一 CLOSED session 兩筆不同接通證據在 timeline_projection.py:942 拋 ValueError → 每個 session 依更新時間、建立時間、ID 降序選一筆並先讀完結果 | test_thread_http.py::test_transfer_uses_bound_live_session 核對四個 GET、最新引用與非即時連線 | 舊紀錄用合成列，新紀錄走 Gateway，PG 以同版 CI 為準 |
| F3 environment_isolation | journeys trace → work_trace → transaction | 非員工進入連線，三種連線故障逸出 → 403、503 | test_threads.py -k work_trace，4 failed → 4 passed。test_work_trace_filters_threads_and_rechecks_work 驗證同案過濾與撤權 | PG 以同版 CI 為準 |
| F4 environment_isolation | run_turn.read → View reader | 次級交易撤權後仍讀取 → 讀取前拒絕 | test_threads.py -k secondary，1 failed → 1 passed。test_http_citations 在 StoreSession 撤權時檢查零次檢索，復權後一次 | 單元模擬 Agent 呼叫，PG 模擬檢索引擎 |
