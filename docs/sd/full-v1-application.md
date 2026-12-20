# Full V1 應用入口（FV1-APP）

基線為 `origin/dev` 的 ENG-06 Workbench、FV1-ONBOARD、FV1-EXECUTION、FV1-CHANNELS
與 FV1-DELIVERY。這一層只處理經驗證的 HTTP context、互動資料契約與入口一致性；不
指定 Google 視覺、頁面布局或前端元件。

## 組裝與範圍

`services/application/http.py::Application` 是單一 WSGI application。啟動端
`python -m services.application --port 8080` 可用 `dev-merchant`、`dev-partner` 合成
opaque token 演練實際 HTTP 路由與真正 `WorkbenchService` 命令；它使用明示的
`InMemoryWorkbenchRepository`，故只可作開發資料，不是假的前端、也不是 production
持久化宣告。正式組裝必須傳入 PostgreSQL repository、登入 middleware 的
`SessionResolver`、旅客可見投影，並交由既有受管 HTTP host 執行。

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
| AOH-03、05、08；UI-01、03、11、12、23；V1-AT-003、043、047、051 | `Application`、`StaticSessionResolver`；既有 `WorkbenchService` | 舊版僅有假定 REST 契約、沒有可呼叫 HTTP app → 新入口從驗證 session 導出 context，總覽／搜尋／深連結共用 work ID | `tests/full_v1/application/test_http_entrypoint.py::test_authenticated_commands_and_all_read_entries_share_one_work`；本 VM 缺 pytest 未執行；以相同正式 WSGI 路由的無框架 probe 通過（建立 work、三個讀入口、拒絕升權、partner 與失效 session） | 未啟動受限 VM 的 server、瀏覽器與 PG；由 hosted workflow 驗證 |
| 合作模型與自有入口同一授權邊界 | `_body` 拒絕 context claims、partner route capability gate | 舊版無 HTTP boundary → body 指定 tenant／角色拒絕；merchant 不能呼叫 partner route | `test_request_context_cannot_escalate_tenant_role_or_partner_scope`；待可用 pytest 重跑 | 正式 OIDC／合作 credential middleware 由部署組裝提供 |
| 旅客不揭露內部資料；登入失效與深連結 | traveler 白名單、`_context`、`WorkbenchError` 映射 | 舊版無入口 → 旅客投影移除 internal fields；失效／跨 tenant 使用 problem envelope | `test_expired_or_cross_tenant_links_do_not_disclose_work_and_use_problem_envelope`、`test_traveler_projection_cannot_expose_merchant_internal_fields`；待可用 pytest 重跑 | 真實旅客 identity proof、通知 delivery、瀏覽器與真實供應商未驗 |

靜態驗證與測試分開報告；不得把 WSGI route 測試視為 PostgreSQL、瀏覽器、電話、渠道
或上線驗收。
