# FV1-APP-SINGLE-ENTRY 交付與驗證證據

- 基線：`54087340`（`origin/dev`，已含 DEV-71 `288ae60e`），並於續作時正常合併最新 `origin/dev` `c3e2429b`（PR #569 `FV1-RETIRE-DUPLICATES-DEV-2`）。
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
| 修復（F4） | `services/application/booking.py:Booking.dispatch`、`Booking.reconcile_payments` | `dispatch` 補接 `AuthorizationError`、`TaskLeaseContendedError`、`CapabilityUnavailableError`；`reconcile_payments` 補接 `ValueError`（付款歸屬／路由／狀態衝突）；同步 `specs/full_v1/application/README.md` 三支 worker 例外清單；新增 `tests/full_v1/application/test_booking_dispatch_isolation.py` 與 `tests/db/full_v1_application/test_managed_booking.py` 兩支雙案 PG 回歸 |
| 修復（F5，CI `ec18849b`） | `services/application/booking.py`（`BookingAuthority.__init__`、`challenge`、`Booking._authority`）、`services/application/refunds.py`（`_Review.traveler_challenge`／`consume_nonce`／`merchant`／`traveler`、`Refunds.__call__`）、`tests/db/full_v1_booking/test_demand_revision.py:Shop.dispatch` | 修復完整 CI `db-repository-tests`（run `52098597490` / job `161093972515`）13 項失敗之 5 項根因，並新增 `tests/full_v1/application/test_ci_pg_regressions_unit.py`（6 項免 PG 回歸；產品碼不保留舊 shim） |
| 清理（F3） | `services/application/store.py` | 移除重複 `_production_account`，改自 `services/application/threads.py` 匯入 |
| 清理（F3，六份核准文件＋既有文件） | `docs/operations/unified-conversation.md`（L43、L110）、`docs/sd/full-v1-application.md`（L52、L105）、`docs/sd/conversation-reuse.md`（L7、L14–15）、`specs/full_v1/agency/acceptance.md`（L69）、`docs/operations/full-v1-recovery.md`（L335、L343–344）、`docs/verification/workbench-browser/README.md`（L85）、`docs/operations/full-v1-dev.md`（L197） | 現行說明改為唯一入口；歷史列保留原文與原 SHA／行號／通過數，另加註現行位置（見 §5 對照表） |
| 新增測試 | `tests/full_v1/application/test_single_entry_assembly.py`、`test_traveler_work.py`、`test_refund_consume_isolation.py` | 涵蓋受管組裝、導入唯一建構點、五種 worker、決定清單 `paused`／`unavailable`／503 透傳、旅客投影、退款逐案隔離 |
| 更新 PG 測試 | `tests/db/full_v1_application/test_traveler_work_pg.py`、`test_managed_booking.py`、`test_managed_refund_http.py`、`test_managed_journey.py` | 取自純淨 `bb2b6fb3` 遷移至 `run_worker`，並於 `test_managed_refund_http.py` 新增同店兩案新送件與查核隔離回歸 |

## 4. 驗收對照（GUIDE §0.7）

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| 受管 factory 422／404 重現與補齊 | `services/application/http.py`、`threads.py` | 見 §1；修正前 6 條 404 → 修正後全部明確 `422` 或授權拒絕 | 本機 Python probe（§1） | PG 實讀寫待 hosted `db-repository-tests` |
| 唯一組裝與環境隔離 | `threads.py:create_application`、`__main__.py`、`run_full_v1.py`、`api_server.py` | 重複組裝已移轉刪除；`PRODUCTION` 拒收合成依賴 | `validate_repository.py` 退出 0（12 原始檔、1662 連結、5 JS）；`check_secret_hygiene.py`、`git diff --check`、`py_compile` 退出 0；完整非 DB `/tmp/venv/bin/python -m pytest -q tests --ignore=tests/db` 退出 0（7886 passed, 1449 warnings, 1411.44s） | PG、migration 與瀏覽器 E2E 本機未實跑，待新 SHA hosted CI 驗證 |
| 五種背景工作 `run_worker` | `http.py:Application.run_worker` | `run_thread_worker` 已刪除，統一為 5 操作 | `test_single_entry_assembly.py`＋`test_thread_http.py` | PG 重啟無重複寫入待 hosted CI |
| 決定清單逐筆授權、`paused` 與 DEV-71 保留 | `decisions.py`、`booking.py`、`refunds.py` | 保留 DEV-71 `accepted()`、`bound()`、`member_tx`、`ReviewedContent`，新增 `paused`（`3c538a64`）與 503 透傳 | `test_decisions.py`、`test_single_entry_assembly.py` | PG 競態鎖測試待 hosted `test_decisions_http.py` |
| 導入唯一建構點與題庫界線 | `store.py:build_onboarding_runtime`、`StoreServices.onboard` | 缺協作器時來源索引／撤回明確 422，合成登入拒絕寫入 | `test_single_entry_assembly.py` | 題庫協作器接線屬題庫母卡後續作業 |
| 訂位環境綁定與舊收據相容 | `services/fulfillment/service.py:booking_account`、`reservation_source.py` | 未識別環境於副作用前拒絕 | `tests/full_v1/booking/test_quote_refresh.py` | 無真實供應商交易 |
| F1 退款 worker 單案隔離（退修 `23189bd8`） | `services/application/refunds.py:Refunds.consume`、`tests/full_v1/application/test_refund_consume_isolation.py`、`tests/db/full_v1_application/test_managed_refund_http.py` | 舊版 `23189bd8` probe：查核／新送件於 A 撤權或來源暫停時 3 次皆中止、B 處理 0 次（對照組 3 次）→ 修正版逐案隔離並回報第一個錯誤，B 完成 1 次、A 恢復後以原鍵接續、`_Withdrawn` 靜默、DB／程式錯誤不吞 | `/tmp/venv/bin/python -m pytest -q tests/full_v1/application/test_refund_consume_isolation.py tests/full_v1/application/test_single_entry_assembly.py` 退出 0（40 passed）；全套 `tests/full_v1/ --ignore=tests/db` 退出 0（3500 passed, 920 warnings）；PG 雙案新送件／查核已補碼與 import 檢查 | 本機無 PG16，新增 PG 雙案回歸待 hosted `db-repository-tests` |
| F2 付款交接／返回路由契約與證據（退修 `23189bd8`） | `specs/full_v1/application/README.md`、`specs/full_v1/application/single-entry-evidence.md` | §1 補列實測：`create_application(unconfigured)` 旅客／商家 `403 SCOPE_DENIED`；`Application(booking=None)` 旅客 `422 CAPABILITY_UNAVAILABLE`、商家 `403`；README 同步受管 `Refunds` 說明 | 本機 probe + `python3 scripts/validate_repository.py` 退出 0（12 原始檔、1662 連結、5 JS） | 完整付款端到端 PG 流程待 hosted `db-repository-tests` |
| F3 重複邏輯與失效引用（退修 `23189bd8`） | `services/application/store.py`（留 `threads.py:_production_account`）及六份核准文件＋`docs/operations/full-v1-dev.md` | 重複 `_production_account` 已移除；六份核准文件與 `full-v1-dev.md` 已補齊現行入口註記並保留歷史原文／SHA／通過數；程式與測試零失效呼叫 | `git grep` 反搜確認（§5）；`tests/full_v1/application/`、`tests/full_v1/booking/`、`tests/full_v1/integration/`、`test_recovery_runbook_steps.py`、`test_travel_voice_candidate_regressions.py`（581 passed, 37 warnings）；DB 測試可收集（227 collected）；`validate_repository.py` 退出 0 | 範圍外兩份純文件舊引用已列 §5 交 `FV1-RETIRE-DUPLICATES` 接手 |
| F4 訂位與付款 worker 單案隔離（退修 `0da35b1f`） | `services/application/booking.py:Booking.dispatch`、`Booking.reconcile_payments`；`specs/full_v1/application/README.md`；`tests/full_v1/application/test_booking_dispatch_isolation.py`；`tests/db/full_v1_application/test_managed_booking.py` | 舊版 `0da35b1f` 重跑 `/tmp/fv1_booking_probe.py`：`NEW merchant_revoked` 3 次皆 `AuthorizationError(AUTHORIZATION_REVOKED)` 且 `B processed=0`；`UNKNOWN lease` 3 次皆 `TaskLeaseContendedError(TASK_LEASE_CONTENDED)` 且 `B processed=0` → 修正版兩項 3 次皆維持原例外且 `B processed=1`（對照組與 `work_revoked` 亦維持 `B processed=1`）；`dispatch` 另補接 `CapabilityUnavailableError`，`reconcile_payments` 另補接 `ValueError`；README 同步三支 worker 實際例外清單 | `PYTHONPATH=. /tmp/venv/bin/python /tmp/fv1_booking_probe.py` 退出 0；`py_compile` 退出 0；`/tmp/venv/bin/python -m pytest -q tests/full_v1/application/test_booking_dispatch_isolation.py tests/full_v1/application/test_refund_consume_isolation.py tests/full_v1/application/test_single_entry_assembly.py` 退出 0（72 passed, 17 warnings）；`/tmp/venv/bin/python -m pytest -q tests/full_v1 --ignore=tests/db` 退出 0（3532 passed, 920 warnings, 175.98s）；`--collect-only` 收集 10 項（含新增兩支 PG 雙案回歸）；`validate_repository.py`、`check_secret_hygiene.py`、`git diff --check` 退出 0 | 兩支新增 PG 雙案回歸已在 `ec18849b` hosted `db-repository-tests`（run `52098597490`）通過 |
| F5 完整 CI `db-repository-tests` 13 項失敗修復（`ec18849b`） | `services/application/booking.py`（`BookingAuthority.__init__` 補 `AND d.revision=1` 與受管跨旅客 `WorkNotFoundError` 404、`BookingAuthority.challenge(customer=True)` 移除 `self.unchanged()` 阻斷 `nonce`、`Booking._authority` 於 `lock_authority` 後呼叫 `decisions.require_member`）；`services/application/refunds.py`（`_Review` 商家改以 `digest` 簽發／核對 nonce、旅客保留 `traveler_challenge`、`Refunds.__call__` 於 `lock_authority` 後重檢非旅客 `decisions.require_member`）；`tests/db/full_v1_booking/test_demand_revision.py:Shop.dispatch`（僅測試相容歷史 `FIXED` `functools.partial`）；新增 `tests/full_v1/application/test_ci_pg_regressions_unit.py` | 舊版 `ec18849b` 完整 CI PR 合併結果（實際檢出 `afc6af0` = `ec18849b` 併入 `c3e2429b`，PR head `ec18849b`）：`validate`（job `161093972923`）、`db-migration-lifecycle`（job `161093972929`）、`workbench-browser`（run `52098597422` / job `161093971683`）、`workbench-api-browser`（job `161093971245`）皆 SUCCESS；`db-repository-tests`（run `52098597490` / job `161093972515`）13 failed / 1670 passed（1：`test_quote_moved_to_another_booking_does_not_block_that_booking`；2：`test_managed_booking_uses_live_case_and_order_grant_without_crossing_stores[False/True]`；3：`test_unusable_recorded_revision_requires_new_quote[confirm-missing/text/boolean]`；4：`test_membership_expiring_while_waiting_for_a_lock_is_refused` 4 項；2：`test_refund_decision_must_still_belong_to_the_preview[same-*]`；1：`test_releases_with_same_business_input[fixed]`）→ 5 項根因皆已對位修正並補免 PG 回歸 | `py_compile` 退出 0；`/tmp/venv/bin/python -m pytest -q tests/full_v1/application/test_ci_pg_regressions_unit.py tests/full_v1/application/ tests/full_v1/booking/ tests/full_v1/integration/ tests/full_v1/acceptance/test_travel_voice_candidate_regressions.py` 退出 0（347 passed, 17 warnings, 15.54s）；`--collect-only` 5 支 PG 測試檔退出 0（149 collected in 2.50s）；`validate_repository.py`（12 原始檔、1662 連結、5 JS）、`check_secret_hygiene.py`、`git diff --check` 退出 0 | 本機無 PG16 且不啟動伺服器／Playwright／Compose；13 項 PG 回歸與完整 CI 須待新 SHA hosted GitHub Actions 驗證 |

## 5. 全倉反向搜尋、舊新對照與範圍外純文件清單

### 5.1 反向搜尋結果

以本卡刪除或改名符號（`run_thread_worker`、`booking.command`、`booking.dispatch`、`booking.fulfillment`、`refunds.preview`、`refunds.consume`、`refunds.merchant`、`refunds.traveler`、`decisions.pending`、`offers.inquire`、`_booking_account_id`、`LocalThreadedServer`、`LocalServer`）執行全倉 `git grep`：

- **程式與測試（`services/`、`scripts/`、`tests/`）**：**零失效呼叫**。
  - `scripts/run_full_v1.py:30,477` 為重新命名後的 `_LocalThreadedServer`；`L1029,1031` 為 `application._booking.dispatch` 與 `application._refunds.consume`。
  - `services/application/http.py:477,624,627` 為 `self._refunds.preview`、`self._refunds.consume`、`self._booking.dispatch`。
  - `tests/db/full_v1_application/decision_shop.py:40,63`、`test_managed_refund_http.py:109`、`tests/db/full_v1_booking/test_demand_revision.py:78` 皆已呼叫 `Booking.dispatch`／`Refunds.consume`。
  - `tests/full_v1/connectors/test_controlled_provider_adapter.py:258` 為受控 connector 實例方法，與 `services/application/booking.py` 無關。
  - `tests/db/full_v1_agency/test_package_demand_revision.py` 經 `/tmp/venv/bin/python -m pytest --collect-only` 確認可正常匯入與收集（共 227 項與 `test_demand_revision.py`、`tests/db/full_v1_application/` 一併收集，無 import/語法錯誤）。
- **六份核准文件與 `docs/operations/full-v1-dev.md`**：僅保留已加註現行唯一入口之歷史紀錄列，現行說明已改寫。

### 5.2 六份核准文件（及範圍內 `full-v1-dev.md`）舊新對照

| 檔案與行號 | 性質 | 舊引用 | 現行唯一入口／註記 |
| --- | --- | --- | --- |
| `docs/operations/unified-conversation.md` L43 | 歷史列 | `run_thread_worker` | 保留原文，加註現行由 `Application.run_worker(..., operation="turn")` 承接 |
| `docs/operations/unified-conversation.md` L110 | 現行說明 | `run_thread_worker` | 改為 `Application.run_worker`（含 `operation="turn"` 等五種受管工作） |
| `docs/sd/full-v1-application.md` L52 | 歷史列 | `__main__.traveler_work` | 保留原文，加註現行由 `services/application/traveler.py:project_work`／`TravelerWork` 與 `__main__.py:authorize_traveler` 承接 |
| `docs/sd/full-v1-application.md` L105 | 歷史列 | `run_thread_worker` | 保留原文，加註現行由 `Application.run_worker(..., operation="turn")` 承接 |
| `docs/sd/conversation-reuse.md` L7、L14–15 | `7ef56798` 基線對照 | `create_dev_application`、`channels.apply` `book`、`refunds.preview`、`booking.py:command`、`inbound_event` | 保留原文，分別加註 `threads.py:create_application`、`booking.py:Booking.intake` → `journey.py:intake`、`refunds.py:Refunds.preview`、`booking.py:Booking.__call__` 及經 `create_application` 注入 |
| `specs/full_v1/agency/acceptance.md` L69 | 現行契約 | `booking.command` | 改為 `Booking.__call__`（`services/application/booking.py`，經 `_review`） |
| `docs/operations/full-v1-recovery.md` L335、L343–344 | `8d0fd912` 歷史盤點 | 舊 `http.py`／`__main__.py`／`run_full_v1.py` 行號及 `booking.dispatch`、`refunds.consume` | 保留原文與原行號，加註合併 `c3e2429b` 後實測行號（含 `services/workbench/service.py:521`、`scripts/run_full_v1.py:1017–1033`、`http.py:465–489,585–589,592`、`__main__.py:94–110,124–140`、`threads.py:600`、`runtime.py:90–101`、`receipts.py:114–139`、`fulfillment/service.py:888–893`） |
| `docs/verification/workbench-browser/README.md` L85 | 歷史列 | `refunds.merchant()` | 保留原文，加註現行由 `services/application/refunds.py:Refunds.__call__` 經 `_Review.merchant()` 承接 |
| `docs/operations/full-v1-dev.md` L197 | 歷史列 | `refunds.py` 的 `traveler` 和 `consume` | 保留原文，加註現行由 `Refunds.__call__` 經 `_Review.traveler` 與 `Refunds.consume` 承接 |

### 5.3 範圍外純文件舊引用（交 `FV1-RETIRE-DUPLICATES` 接手）

- `specs/full_v1/onboarding/dynamic-vertical.md`：L35（`offers.py#L24-L35` 實際已移至 L100–L115）、L36（`offers.py#L62` 舊 `selected` 分支已隨重構移轉至 `journey.py:intake`）。
- `support/unblock/FV1-ONBOARD-AUTO-QUESTION-BANK-20261226/FV1-ONBOARD-AUTO-QUESTION-BANK-20261226-UNBLOCK-PLANNING-DECISION.md`：L45、L222–223、L226、L243（歷史規劃決議紀錄，指向舊 `__main__.py` 行號）。
- 備註：`docs/collaboration/herdr-handoff.md:62` 所引 `create_dev_application` 仍為隔離開發有效入口（委派 `create_application`）。

### 5.4 本機未實跑項目（待新 SHA hosted CI 驗證）

- 本 VM 無 PostgreSQL 16 且受限不得啟動產品伺服器、Playwright 或 Docker Compose，未沿用舊候選結果：
  - `db-migration-lifecycle`（PostgreSQL 16 migration 升降版）
  - `db-repository-tests`（`pytest tests/db -v`，含 `test_managed_booking.py` 新增 `test_managed_booking_dispatch_isolates_revoked_merchant_approval` 與 `test_managed_payment_lookup_isolates_external_tx_already_attributed`、`test_managed_refund_http.py` 雙案隔離回歸、`test_managed_journey.py`、`test_traveler_work_pg.py`、`test_decisions_http.py`、`test_demand_revision.py`、`test_package_demand_revision.py`）
  - `workbench-browser`（合成 API 瀏覽器引擎模擬）
  - `workbench-api-browser`（正式 `Application`＋PostgreSQL 16 瀏覽器引擎模擬）
