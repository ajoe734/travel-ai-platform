# FV1-ONBOARD-DYNAMIC-VERTICAL 動態業態設定與硬編碼盤點

本文件對應任務 `FV1-ONBOARD-DYNAMIC-VERTICAL-20261226`。目標是讓未知業態進來時，導入層能以有版本、租戶專屬、附依據的資料模型建立業態設定草案，不再限於寫死的五種業態；同時保留既有五種業態與 v1 快照的完整相容性，並盤點交易層尚存的寫死業態。

## 契約與安全邊界

實作位於 `services/onboarding/verticals.py`、`progress.py`、`readiness.py`、`service.py`、`install.sql` 與 `uninstall.sql`。

1. **有版本的業態設定（`VerticalConfig`）**：
   - 包含 `name`、`version`、`clarification_fields`、`document_fields`、`live_fields`、`owner_scope`、`status`（`BUILTIN` / `DRAFT` / `CONFIRMED`）、`capacity_model`、`basis`（`FieldBasis`）、`conflicts`（`DraftConflict`）與 `promotion_requires_review`。
   - 既有五種業態（`lodging`、`agency`、`transport`、`experience`、`ticket`）轉為 `BUILTIN_VERTICALS`（`version="builtin-v1"`、`owner_scope=None`、`promotion_requires_review=False`）。自訂業態不可覆寫內建名稱。
   - `Progress.snapshot()` 在無自訂業態時不輸出 `vertical_configs` 鍵，維持與既有 v1 快照位元組一致；`Progress.restore()` 相容舊版無該鍵快照，並拒絕 `status="BUILTIN"` 的租戶儲存內容或跨商家 `owner_scope`。
2. **草案產生與依據（`draft_vertical_config`）**：
   - 依商家說明與已登記來源（`READ` / `PARTIAL` 欄位與宣告之 `operations`）產生專屬 `DRAFT`，支援注入式 `drafter`（測試使用假模型）。
   - 每一欄位必附 `FieldBasis`（`source_kind`、`evidence_ref`、`rationale`），並與共通項目合併。
   - 模型輸出防禦：忽略並標記 `FORBIDDEN_MODEL_FIELD`（`authorized`、`approved`、`production_enabled`、`confirmations`、`policies`、`prices`、`quotas`、`inventory_counts`）；缺少依據的項目不自動採用（`MISSING_EVIDENCE`）；即時或交易欄位（`NEVER_DOCUMENT_FIELDS`）不可降級為文件回答（`LIVE_FIELD_CANNOT_BE_DOCUMENT`）；不支援的 `capacity_model` 會捨棄並記錄 `UNSUPPORTED_CAPACITY_MODEL`。
   - 只詢問缺少或衝突的項目：`questions_to_ask` 只列出 `MISSING`、`MISSING_LIVE_SOURCE` 與 `CONFLICT`，已被來源涵蓋且無衝突的項目不重複詢問。
3. **租戶隔離與平台升級審查**：
   - 新增 append-only、強制啟用 RLS 的 `onboarding_vertical_config` 表（`tenant_id`、`vertical_key`、`version` 主鍵），只允許同租戶 `MANAGER` 讀寫。
   - `Onboarding.export_platform_promotion_proposal()` 輸出不含 `tenant_id`、`merchant_id`、`owner_scope`、`evidence_ref`、`rationale` 或衝突細節的去識別化提案，固定標記 `requires_platform_review=True`、`platform_approved=False`、`sanitized=True`。
4. **交易門檻與客服可用性**：
   - 文件問答（`faq`）與客服渠道（`channel`、`phone`）不受容量模型缺件封鎖，新業態可直接導入使用。
   - 交易相關操作（`TRANSACTION_FIELDS` 與自訂 `live_fields`）在自訂業態未對應至 `SUPPORTED_CAPACITY_MODELS`、未 `CONFIRM_VERTICAL`、或尚有未解衝突時，一律 `BLOCKED` 並列出缺件（`MISSING_CAPACITY_MODEL`、`UNCONFIRMED_VERTICAL_CONFIG`、`UNRESOLVED_VERTICAL_CONFLICT`）；確認後仍須核對連接器 `inventory_model`（`payment`/`refund` 需 `PAYMENT`，其餘比對允許之容量模型集合）、沙箱驗證證據、授權、同意與政策。尚未對應正式操作契約的自訂即時欄位固定回傳 `UNMAPPED_OPERATION` 且維持 `BLOCKED`。

## 寫死業態盤點清單（本卡僅盤點，不擴大修改）

以下列出 `services/application/offers.py`、`services/fulfillment/` 及相鄰模組中仍寫死的五種業態（`lodging`、`agency`、`transport`、`experience`、`ticket`／`travel_service`），以及新業態要能完成實際交易還缺的條件。

| 檔案與位置 | 寫死的業態判斷 | 新業態要能交易還缺什麼 |
| --- | --- | --- |
| [offers.py](../../../services/application/offers.py#L14) | `KINDS = ("lodging", "transport", "experience", "ticket", "travel_service")` | 缺少動態產品種類註冊表，無法從租戶已確認的 `VerticalConfig` 載入報價方案。 |
| [offers.py](../../../services/application/offers.py#L24-L35) | `products` 字典寫死五種合成資源、連接器與 `terms` 結構 | 缺少依 `capacity_model` 與來源帳戶組裝 `Product` / `Provider` 的工廠或轉接契約。 |
| [offers.py](../../../services/application/offers.py#L62) | `selected = requirements if kind == "agency" else {kind: requirements[kind]}` | 缺少「組合行程」與「單項新業態」的查詢路由判斷（不應只靠 `kind == "agency"`）。 |
| [quote_availability.py](../../../services/fulfillment/quote_availability.py#L95-L120) | `read_inventory` 以 `if/elif` 寫死五種 `product.kind`，其餘拋出 `Unavailable("unsupported capacity model")` | 須改為依已註冊的容量模型轉接器（或 `inventory_model` 分派）讀取庫存，而非寫死 `product.kind`。 |
| [quote_availability.py](../../../services/fulfillment/quote_availability.py#L129-L170) | `_capacity` 以 `if/elif` 寫死五種 `product.kind` 的人數與庫存換算規則，其餘拋出 `Unavailable("unsupported capacity model")` | 須將容量單位檢核抽離為可重用的容量模型策略（例如 `ROOM_NIGHT`、`TIMESLOT`、`TICKET_RESERVATION`、`DEPARTURE_SEAT_OR_VEHICLE`、`SUPPLIER_CONFIRMATION`），供新業態對應或註冊新模型。 |
| [quote_availability.py](../../../services/fulfillment/quote_availability.py#L248) | `if product.kind != "travel_service":` 跳過庫存內容雜湊核對 | 須改為以容量模型／讀取來源契約宣告「使用原生版號或內容雜湊」，而非特例判斷 `travel_service`。 |
| [booking_provider.py](../../../services/fulfillment/booking_provider.py#L9-L12) | `atomic(quote)` 寫死 `ticket`、`travel_service`、`experience`（含 `shared`）與 `lodging`（`rooms > 1`） | 須改由容量模型或能力描述符宣告是否採原子 `reserve_quote` 寫入。 |
| [booking_provider.py](../../../services/fulfillment/booking_provider.py#L15-L39) | `check_writer` 寫死 `experience`、`transport` 及四項 `model` 對照表（`ROOM_NIGHT`、`TIMESLOT`、`TICKET_RESERVATION`、`SUPPLIER_CONFIRMATION`、`TIMESLOT_SHARED`、`MULTI_ROOM_NIGHT`） | 缺少依 `VerticalConfig.capacity_model` 選擇 `operation`、`lookup` 與檢核 `inventory_model` 的通用對照介面。 |
| [booking_provider.py](../../../services/fulfillment/booking_provider.py#L42-L53) | `reserve` 以 `if/elif` 分派 `lodging`、`transport` 與預設 `create_booking` | 須補齊新業態對應到 `reserve_quote` 或標準化訂位參數的 adapter 契約，避免誤落入 `experience` 預設分支。 |
| [booking_provider.py](../../../services/fulfillment/booking_provider.py#L56-L59) | `lookup` 寫死 `quote["kind"] == "transport"` 才呼叫 `connector.lookup(tenant, "transport.reserve", ...)` | 須依該筆訂單實際執行的 `operation` 決定查核端點，不應寫死業態名稱。 |
| [service.py](../../../services/fulfillment/service.py#L1061) | `_require_booking_source` 寫死白名單 `("experience", "lodging", "transport", "ticket", "travel_service")` | 須改為檢查該租戶是否具備有效、已確認且對應支援容量模型與連接器能力的業態設定。 |
| [package.py](../../../services/agency/package.py#L47)（鄰近模組附註） | `if offer["kind"] == "lodging" and offer["terms"]["check_in"] != ...` | 若新業態採用 `ROOM_NIGHT` 類住宿容量模型且含 `check_in`，須改依容量模型而非業態名稱判斷。 |

## §0.7 驗收證據表

基線 SHA（修正前，匯出於唯讀暫存目錄重現）：`d12876caadf46800b53aedea2d07d410d5b39cbc`（`origin/dev`）。Python 測試環境為 `/tmp/dev63-venv/bin/python`；靜態與秘密檢查為 `python3`。

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| 未知業態可完成導入並產生附依據的設定草案（含修正前失敗與修正後通過） | `services/onboarding/verticals.py`（`VerticalConfig`、`draft_vertical_config`，含 `source_kind=BUILTIN_CATALOG` 與不合法類型防禦）；`progress.py`（`Progress.vertical_configs`、`draft_conflicts`）；`service.py`（`START` 寫入前驗證）；`tests/full_v1/onboarding/test_unknown_vertical_repro.py`（零新增模組依賴之獨立重現）；`test_dynamic_vertical.py` | **舊版 `origin/dev`（`d12876ca`）**：獨立重現 `test_unknown_vertical_start_reproduction` 失敗（`ValueError: 服務範圍錯誤` at `services/onboarding/progress.py:161`，退出碼 `1`）。**修正版**：同檔通過，且完整里程碑、依據欄位與對抗式假模型防禦測試全數通過。 | 舊版：`git archive origin/dev` 匯出至 `/tmp/fv1-baseline-repro` 後執行 `/tmp/dev63-venv/bin/python -m pytest -q tests/full_v1/onboarding/test_unknown_vertical_repro.py --tb=short`（exit `1`，1 failed）。修正版：`/tmp/dev63-venv/bin/python -m pytest -q tests/full_v1/onboarding tests/full_v1/connectors tests/full_v1/application tests/db/full_v1_onboarding -rs`（exit `0`，164 passed、8 skipped）。 | 真實付費 LLM 草案產生器未接（依規定使用假模型與規則抽取）。 |
| 既有五種業態與既有快照的行為不變 | `verticals.py`（`BUILTIN_VERTICALS`）；`progress.py`（`_QUESTIONS`、`_COMMON`、`_LIVE`、`snapshot` 省略空 `vertical_configs`、`restore` 相容舊鍵）；`service.py`（`POLICY` 使用 `row.get("gaps", ())` 保留既有 mock 契約）；`test_builtin_verticals_and_legacy_v1_snapshot_unchanged` | 既有五種內建業態與無 `vertical_configs` 鍵之 v1 快照位元組與行為維持不變。既有 `test_progress.py`、`test_readiness.py`、`test_commands.py`（含 `test_naive_expiry`）與 `connectors`／`application` 相關測試全數通過。 | `/tmp/dev63-venv/bin/python -m pytest -q tests/full_v1/onboarding tests/full_v1/connectors tests/full_v1/application tests/db/full_v1_onboarding -rs`（exit `0`，164 passed、8 skipped）。 | PG 既有案例於本 VM 缺 `ENG02_ADMIN_DATABASE_URL` 跳過，待 hosted CI `db-repository-tests`。 |
| 只詢問缺少或衝突的項目 | `verticals.py`（`draft_vertical_config` 之 `covered_fields`、`questions_to_ask` 涵蓋所有未解衝突含業態層與被丟棄欄位）；`progress.py`（`draft_conflicts` 不再過濾工作外未解衝突）；`service.py`（`_view` 之 `questions_to_ask`）；`test_only_missing_or_conflicting_items_are_asked`、`test_fake_model_drafter_basis_and_adversarial_guardrails` | `READ`／`PARTIAL` 文件欄位與唯一宣告之操作來源列入 `covered_fields` 且不出現在 `questions_to_ask` 與 `resume()["questions_to_ask"]`；缺項（`MISSING`／`MISSING_LIVE_SOURCE`）與全部未解衝突（含業態層 `bistro`、被丟棄欄位 `ungrounded_rule`、`spoofed_builtin_field`）均精確列出，解決後清除。 | `/tmp/dev63-venv/bin/python -m pytest -q tests/full_v1/onboarding tests/full_v1/connectors tests/full_v1/application tests/db/full_v1_onboarding -rs`（exit `0`）。 | 無。 |
| 新設定有版本且只屬於該商家並有跨租戶測試 | `install.sql`（`onboarding_vertical_config` 強制 RLS）；`verticals.py`（`owner_scope`、`confirm`、`build_platform_promotion_proposal`）；`progress.py`（`restore` 歸屬檢查）；`service.py`（`_load_tenant_vertical`、`_save_tenant_vertical`、`START` 拒絕重複／額外設定與跨渠道來源、`CONFIRM_VERTICAL`、`export_platform_promotion_proposal`）；`test_versioned_tenant_isolation_and_cross_tenant_rejection`、`test_start_rejects_invalid_services_vertical_configs_and_sources`、`tests/db/full_v1_onboarding/test_onboarding.py::test_dynamic_vertical_onboarding_and_cross_tenant_isolation` | 跨租戶來源、跨商家設定注入、重複服務名、額外設定、跨渠道來源、快照竄改均遭拒且無殘留寫入；Tenant A 確認升版 v2 不影響 Tenant B v1 `DRAFT`；平台共用提案去識別化且要求審查。PG 測試另驗證跨租戶 `INSERT` 遭 RLS `InsufficientPrivilege` 拒絕與跨租戶 `START` 遭 `PermissionError` 拒絕。 | 單元測試已通過；PG RLS 跨租戶案例已更新於 `tests/db/full_v1_onboarding/test_onboarding.py`。 | 本 VM 無 `ENG02_ADMIN_DATABASE_URL`，真實 PostgreSQL RLS 測試 8 skipped，待 hosted CI `db-repository-tests` 執行確認。 |
| 沒有對應容量模型或授權時交易操作不會啟用並列出缺件 | `readiness.py`（`_vertical_transaction_gaps`、`inspect_operation`、`inspect_unmapped_live_field`）；`service.py`（`POLICY` 拒絕未對應正式契約之操作）；`test_transaction_gating_and_customer_service_availability` | 文件問答（`faq`）與客服（`channel`、`phone`）立即可用；`booking`、`payment`、`refund` 與未對應自訂即時欄位在缺少容量模型（含已 `CONFIRMED` 但 `capacity_model=None`）、未確認或缺少授權／同意／政策時 `BLOCKED` 並列出具體缺件；對未對應操作執行 `POLICY` 遭拒。 | `/tmp/dev63-venv/bin/python -m pytest -q tests/full_v1/onboarding tests/full_v1/connectors tests/full_v1/application tests/db/full_v1_onboarding -rs`（exit `0`）。 | 真實外部金流／訂位供應商未驗（使用合成 mock）。 |
| 寫死業態的盤點清單完整 | 本文件「寫死業態盤點清單」節（已逐行核對實際行號） | 完整逐行列出 `services/application/offers.py`、`services/fulfillment/quote_availability.py`、`booking_provider.py`、`service.py` 及鄰近模組 `services/agency/package.py` 之硬編碼處與缺件。 | `python3 scripts/validate_repository.py`（exit `0`，1479 條文件連結通過）；`python3 scripts/check_secret_hygiene.py`（exit `0`）。 | 本卡依範圍不修改交易層程式。 |
| 同候選完成 CI 及獨立審查 | 本候選分支 `antigravity2/fv1-onboard-dynamic-vertical-20261226` | 交審時由 `CANDIDATE_SHA` 與 `CANDIDATE_BRANCH` 鎖定候選，待 `Codex` 獨立審查與 hosted CI 綠燈。 | 交接紀錄（交接後由 ReviewBus／GitHub bus 回填 PR 與 CI 結果）。 | Hosted CI（含 `db-repository-tests`）與 Codex 獨立審查待執行。 |
