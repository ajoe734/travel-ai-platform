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
| F1（第 4 輪）：旅客越權與 adapter 輸入例外 | `__main__.traveler_work` 改經 `repository.get_work` 驗證 `principal == context.actor` 與 CUSTOMER；`InvalidApplicationRequest`、onboarding／webhook adapter 與 proposal fields 邊界 | 舊候選以 `get_work_status` 直接讀商家 SERVICE_REVISION work，且 `fields="bad"`、adapter `ValueError` 可逸出為 500 → 商家 work 對 dev traveler 為 `404 WORK_NOT_FOUND`；錯誤輸入皆為 `400 INVALID_REQUEST` | `/tmp/fv1app6env/bin/python -m pytest -q tests/full_v1/application/test_http_entrypoint.py --tb=short`：24 passed；`test_dev_traveler_projection_requires_matching_customer_principal`、`test_proposal_fields_must_be_object_not_an_internal_attribute_error`、`test_adapter_validation_errors_are_problem_responses_without_global_valueerror_masking` | 上游渠道 middleware 仍須先驗證來源後才呼叫耐久 FV1-CHANNELS receipt；本入口不將 payload 身分視為可信 context |
| F5（第 4 輪）：seed、HTTP 完整決策與非 DB 路由回歸 | `tests/db/full_v1_application/test_application_postgres.py`、`tests/full_v1/application/test_http_entrypoint.py` | 舊 PG test 錯把 seed 的 RUNNING work 斷言 `EMPTY`，且只讀三個 GET；新版斷言 north READY／south 不可見，另建無 work tenant 為 EMPTY，走 HTTP create→input→decision→submit，偽 nonce 403、真 nonce 後核對 `approval_record`／`execution_authorization`。非 DB 補 home、101 筆 cursor 搜尋、take-over/return-to-ai、adapter 缺席 422 與六種狀態 | 本機 HTTP：同上 24 passed；`python3 -m py_compile services/application/http.py services/application/__main__.py tests/full_v1/application/test_http_entrypoint.py tests/db/full_v1_application/test_application_postgres.py`：exit 0；PG case 為 hosted-only、未在本 VM 執行 | 本 VM 沒有 `DATABASE_URL`，不可啟動產品 server；需 hosted `pytest tests/db -v` 實跑 PostgreSQL assertion |
| F5（第 5 輪）：PG RLS login 與 service revision schema | `test_application_postgres_context_and_rls_work_read` 以 app DSN 查 `SELECT session_user` 後建立 `store_membership.login_role`；`_proposal` 的 `channels` | 舊候選 `292a17e` 將 membership 寫成 NOLOGIN 群組 `app_role`，與正式 migration `own_membership` 的 `login_role = session_user` 不符，RLS 導致入口回 `403 SCOPE_DENIED`；另以 `OTA` 觸發 service-revision enum `422`。新版寫入真實登入角色並明確斷言 `200/EMPTY`，且以有效的 `WEB` 渠道走 nonce→auth record 路徑 | 最小 HTTP probe：`POST /v1/workbench/works` 搭配 `_proposal` 回 `201`；`/tmp/fv1app6env/bin/python -m pytest -q tests/full_v1/application tests/full_v1_application_views --tb=short`、`python3 scripts/validate_repository.py`、`python3 scripts/full_v1_inventory.py` 與 `py_compile` 本輪重跑；正式 PG 由 hosted `db-repository-tests` 驗證 | 本 VM 沒有 `DATABASE_URL` 且禁止啟動 PostgreSQL／產品服務，因此不能在此執行 PG case；不得把本機 probe 當作 PG 通過 |

靜態驗證與測試分開報告；不得把 WSGI route 測試視為 PostgreSQL、瀏覽器、電話、渠道
或上線驗收。
