# FV1-APP-SINGLE-ENTRY 交付與驗證證據

- 基線：`54087340`（`origin/dev`，已含 DEV-71 `288ae60e`）。
- 參考草稿：`/home/hsinping_hung_cctech_support_com/workspace/travel-ai-platform/.artifacts/task-drafts/convergence`（僅取 `FV1-APP-SINGLE-ENTRY` 相關純淨提交，未整批套用，亦未帶入 `FV1-UI-*`、`FV1-RETIRE-DUPLICATES` 或 `services/onboarding/` 檔案）。
- 限制：本 VM 無本機 PostgreSQL（5432 未監聽），且依規則不啟動產品伺服器、Playwright 或 Docker Compose；資料庫整合與瀏覽器／完整 CI 檢查須由 hosted GitHub Actions 驗證。

## 1. 修正前（`54087340`）vs 修正後（未組裝受管 `create_application`）逐路由結果

以合成 `MERCHANT_USER`（`m`）與 `TRAVELER`（`t`）呼叫 `services.application.threads.create_application`：

| 方法與路徑 | 角色 | 修正前（`54087340`） | 修正後（未組裝能力時） | 說明 |
| --- | --- | --- | --- | --- |
| `GET /v1/context` | `m` | `200 OK` | `200 OK` | 維持 |
| `POST /v1/onboarding/commands` | `m` | `422 CAPABILITY_UNAVAILABLE` | `422 CAPABILITY_UNAVAILABLE` | 注入 `onboarding`＋`organization_id` 後實讀寫 |
| `GET /v1/onboarding` | `m` | `404 RESOURCE_NOT_FOUND` | `422 CAPABILITY_UNAVAILABLE` | 統一委派 `_onboarding_command` |
| `POST /v1/journeys/{work}/inquire` | `m` | `422 CAPABILITY_UNAVAILABLE` | `422 CAPABILITY_UNAVAILABLE` | 改走 `self._booking.intake` |
| `POST /v1/journeys/{work}/book` | `m` | `422 CAPABILITY_UNAVAILABLE` | `422 CAPABILITY_UNAVAILABLE` | 改走 `self._booking.intake`（移除 Journey 旁路） |
| `POST /v1/journeys/{work}/refund` | `m` | `422 CAPABILITY_UNAVAILABLE` | `422 CAPABILITY_UNAVAILABLE` | 改走 `self._refunds.preview` |
| `GET /v1/traveler/works/{work}` | `t` | `403 SCOPE_DENIED` | `403 SCOPE_DENIED` | 無 `traveler_binding` 維持拒絕；注入後驗 `TravelerWork` |
| `GET /v1/decisions` | `m` | `422 CAPABILITY_UNAVAILABLE` | `422 CAPABILITY_UNAVAILABLE` | 注入 `Booking`／`Refunds` 後逐筆驗權、計 `unavailable`／`paused` |
| `POST /v1/bookings/{work}/challenge` | `m` | `404 RESOURCE_NOT_FOUND` | `422 CAPABILITY_UNAVAILABLE` | 已補明確能力拒絕；DEV-71 決策規則保留 |
| `POST /v1/bookings/{work}/approve` | `m` | `404 RESOURCE_NOT_FOUND` | `422 CAPABILITY_UNAVAILABLE` | 同上 |
| `POST /v1/bookings/{work}/confirm` | `t` | `403 SCOPE_DENIED` | `403 SCOPE_DENIED` | 無 `traveler_binding` 維持拒絕 |
| `POST /v1/bookings/{work}/payment-handoff` | `t`／`m` | 未組裝 | `403 SCOPE_DENIED`（未組裝 `create_application`）；`422 CAPABILITY_UNAVAILABLE`（`Application(booking=None)` 帶 `traveler:booking:confirm`）／`403 SCOPE_DENIED`（`m`） | 受管需 `TRAVELER`＋`traveler:booking:confirm`＋非語音綁定與 `_check_collector` |
| `POST /v1/bookings/{work}/payment-return` | `t`／`m` | 未組裝 | `403 SCOPE_DENIED`（未組裝 `create_application`）；`422 CAPABILITY_UNAVAILABLE`（`Application(booking=None)` 帶 `traveler:booking:confirm`）／`403 SCOPE_DENIED`（`m`） | 同上；交易外以原鍵 `payment.capture:{order_id}` 查核 |
| `POST /v1/refunds/{preview}/challenge` | `m` | `404 RESOURCE_NOT_FOUND` | `422 CAPABILITY_UNAVAILABLE` | 已補明確能力拒絕；DEV-71 決策規則保留 |
| `POST /v1/refunds/{preview}/decide` | `m` | `404 RESOURCE_NOT_FOUND` | `422 CAPABILITY_UNAVAILABLE` | 同上 |
| `POST /v1/refunds/{preview}/confirm` | `t` | `403 SCOPE_DENIED` | `403 SCOPE_DENIED` | 無 `traveler_binding` 維持拒絕 |
| `GET /v1/metrics` | `m` | `404 RESOURCE_NOT_FOUND` | `422 CAPABILITY_UNAVAILABLE` | 委派 `StoreServices.view` |
| `GET /v1/support` | `m` | `404 RESOURCE_NOT_FOUND` | `422 CAPABILITY_UNAVAILABLE` | 委派 `StoreServices.view` |

## 2. 與題庫母卡交接介面（導入唯一建構點）

- **唯一建構點**：`services/application/store.py:build_onboarding_runtime(onboarding, *, environment, source_dispatcher=None)`，由 `services/application/threads.py:create_application(..., organization_id=..., onboarding=..., onboarding_dispatcher=...)` 呼叫。
- **注入介面**：傳入 `Onboarding` 實例與選填 `onboarding_dispatcher`：
  - 所有 `onboarding.connectors` 環境必須符合 `environment == "PRODUCTION"`。
  - 若提供 `onboarding_dispatcher`，必須與 `onboarding.source_dispatcher` 為同一物件，且 `dispatcher.index_change_coordinator is onboarding.question_bank`，同時具備 `onboarding.change_with_question_bank`；否則拋出 `ValueError`。
- **尚未接上派送協作器時的拒絕行為**：
  - `action` 為 `SOURCE`、`SOURCE_REPLAY`、`SOURCE_WITHDRAW`、`REPLAY_SOURCE`、`WITHDRAW_SOURCE` 或 `action == "START"` 且 `args.sources` 非空時，受管入口明確回傳 `422 CAPABILITY_UNAVAILABLE`，絕不靜默略過。
  - 其餘導入命令（`RESUME`、不含 `sources` 的 `START` 等）仍透過 `StoreSession` 正常讀寫。
- **合成登入防護（`dadb40bf`）**：已掛載派送協作器時，缺少 `session_id` 或含 `journeys:offline` 的呼叫端執行寫入命令一律拋出 `PermissionError`（403）。
- 本卡未修改 `services/onboarding/`、`services/source_context/` 或 RAGFlow 量測腳本。

## 3. 刪改清單與舊呼叫者清理

| 類別 | 路徑／符號 | 變更 |
| --- | --- | --- |
| 新增 | `services/application/store.py` | `ReportingScope`、`read_notifications`、`build_onboarding_runtime`、`StoreServices` |
| 新增 | `services/application/traveler.py` | `project_work`、`TravelerWork` |
| 刪除／取代 | `Application.run_thread_worker` | 由 `Application.run_worker(authorization, operation, ...)` 取代（五種命令） |
| 刪除／取代 | `booking.command`、`booking.dispatch`、`booking.fulfillment` | 由 `Booking` 類別與 `Booking.development` 取代 |
| 刪除／取代 | `refunds.preview`、`refunds.merchant`、`refunds.traveler`、`refunds.consume` | 由 `Refunds` 類別與 `Refunds.development` 取代 |
| 刪除／取代 | `channels.apply` 的 `"book"` 分支與 `Journey` 訂退旁路 | 移轉至 `Booking.intake` 與 `Refunds.preview` |
| 刪除／取代 | `__main__.py` 內重複 `store_view`、`onboarding_command`、`notifications`、`traveler_work` 與 `api_server.py` 重複靜態檔表 | 改委派 `create_application` 與 `workbench_assets` |
| 遷移 | `scripts/run_full_v1.py` | 共用 `_LoopbackServer`，`tick` 檢查 `application._booking`／`_refunds` 後呼叫 `.dispatch`／`.consume` |
| 遷移 | `tests/db/full_v1_application/decision_shop.py`、`test_thread_http.py`、`tests/db/full_v1_booking/test_demand_revision.py` | 改走 `self.application._booking.dispatch`、`self.application._refunds.consume`、`app.run_worker` |
| 契約／證據 | `services/fulfillment/service.py`、`services/application/reservation_source.py`、`specs/full_v1/booking/webhook_account_binding.md`、`tests/full_v1/booking/test_quote_refresh.py` | 依連接器帳號環境正規化 `booking_account`（`a12ec849`）與相容查回舊 `sandbox` 收據（`6c64e8d2`） |
| 新增 | `POST /v1/bookings/{work}/payment-handoff`、`payment-return` | `http.py`、`booking.py`；補齊角色、空 body、回應、拒絕碼與付款狀態於 `specs/full_v1/application/README.md` v1.2 |
| 修復（F1） | `services/application/refunds.py:Refunds.consume` | 逐案隔離已知單案拒絕例外（保留 `_Withdrawn` 靜默語意與 DB／程式錯誤透傳），最後回報第一個錯誤 |
| 清理（F3） | `services/application/store.py` | 移除重複 `_production_account`，改自 `services/application/threads.py` 匯入 |
| 待擴充範圍（F3） | `docs/operations/unified-conversation.md`、`docs/sd/full-v1-application.md`、`docs/sd/conversation-reuse.md`、`specs/full_v1/agency/acceptance.md`、`docs/operations/full-v1-recovery.md`、`docs/verification/workbench-browser/README.md` | 仍指向已刪除符號（`run_thread_worker`、`booking.command`、`booking.dispatch`、`refunds.consume`、`refunds.merchant`），超出目前 `write_scopes`，待 Supervisor 擴充後補改 |
| 新增測試 | `tests/full_v1/application/test_single_entry_assembly.py`、`test_traveler_work.py`、`test_refund_consume_isolation.py` | 涵蓋受管組裝、導入唯一建構點、五種 worker、決定清單 `paused`／`unavailable`／503 透傳、旅客投影、退款逐案隔離 |
| 更新 PG 測試 | `tests/db/full_v1_application/test_traveler_work_pg.py`、`test_managed_booking.py`、`test_managed_refund_http.py`、`test_managed_journey.py` | 取自純淨 `bb2b6fb3` 遷移至 `run_worker`，並於 `test_managed_refund_http.py` 新增同店兩案新送件與查核隔離回歸 |

## 4. 驗收對照（GUIDE §0.7）

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| 受管 factory 422／404 重現與補齊 | `services/application/http.py`、`threads.py` | 見 §1；修正前 6 條 404 → 修正後全部明確 `422` 或授權拒絕 | 本機 Python probe（§1） | PG 實讀寫待 hosted `db-repository-tests` |
| 唯一組裝與環境隔離 | `threads.py:create_application`、`__main__.py`、`run_full_v1.py`、`api_server.py` | 重複組裝已移轉刪除；`PRODUCTION` 拒收合成依賴 | `validate_repository.py` 退出 0（12 原始檔、1662 連結、5 JS）；`py_compile` 退出 0；`pytest -q tests/full_v1/ --ignore=tests/db` 退出 0（3478 passed, 920 warnings） | 瀏覽器 E2E 待 hosted `workbench-api-browser` |
| 五種背景工作 `run_worker` | `http.py:Application.run_worker` | `run_thread_worker` 已刪除，統一為 5 操作 | `test_single_entry_assembly.py`＋`test_thread_http.py` | PG 重啟無重複寫入待 hosted CI |
| 決定清單逐筆授權、`paused` 與 DEV-71 保留 | `decisions.py`、`booking.py`、`refunds.py` | 保留 DEV-71 `accepted()`、`bound()`、`member_tx`、`ReviewedContent`，新增 `paused`（`3c538a64`）與 503 透傳 | `test_decisions.py`、`test_single_entry_assembly.py` | PG 競態鎖測試待 hosted `test_decisions_http.py` |
| 導入唯一建構點與題庫界線 | `store.py:build_onboarding_runtime`、`StoreServices.onboard` | 缺協作器時來源索引／撤回明確 422，合成登入拒絕寫入 | `test_single_entry_assembly.py` | 題庫協作器接線屬題庫母卡後續作業 |
| 訂位環境綁定與舊收據相容 | `services/fulfillment/service.py:booking_account`、`reservation_source.py` | 未識別環境於副作用前拒絕 | `tests/full_v1/booking/test_quote_refresh.py` | 無真實供應商交易 |
| F1 退款 worker 單案隔離（退修 `23189bd8`） | `services/application/refunds.py:Refunds.consume`、`tests/full_v1/application/test_refund_consume_isolation.py`、`tests/db/full_v1_application/test_managed_refund_http.py` | 舊版 `23189bd8` probe：查核／新送件於 A 撤權或來源暫停時 3 次皆中止、B 處理 0 次（對照組 3 次）→ 修正版逐案隔離並回報第一個錯誤，B 完成 1 次、A 恢復後以原鍵接續、`_Withdrawn` 靜默、DB／程式錯誤不吞 | `/tmp/venv/bin/python -m pytest -q tests/full_v1/application/test_refund_consume_isolation.py tests/full_v1/application/test_single_entry_assembly.py` 退出 0（40 passed）；全套 `tests/full_v1/ --ignore=tests/db` 退出 0（3500 passed, 920 warnings）；PG 雙案新送件／查核已補碼與 import 檢查 | 本機無 PG16，新增 PG 雙案回歸待 hosted `db-repository-tests` |
| F2 付款交接／返回路由契約與證據（退修 `23189bd8`） | `specs/full_v1/application/README.md`、`specs/full_v1/application/single-entry-evidence.md` | §1 補列實測：`create_application(unconfigured)` 旅客／商家 `403 SCOPE_DENIED`；`Application(booking=None)` 旅客 `422 CAPABILITY_UNAVAILABLE`、商家 `403`；README 同步受管 `Refunds` 說明 | 本機 probe + `python3 scripts/validate_repository.py` 退出 0（12 原始檔、1662 連結、5 JS） | 完整付款端到端 PG 流程待 hosted `db-repository-tests` |
| F3 重複邏輯與失效引用（退修 `23189bd8`） | `services/application/store.py`（留 `threads.py:_production_account`） | 重複 `_production_account` 已移除，只剩 `threads.py:595` 一份 | `grep -rn "def _production_account" services/` + `test_single_entry_assembly.py` 退出 0 | 其餘 6 份失效引用文件不在目前 `write_scopes`，已回報阻塞待 Supervisor 擴充後補改 |
