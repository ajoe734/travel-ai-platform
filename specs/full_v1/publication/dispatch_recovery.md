# FV1-PUBLISH-DEV-4 發布領取後中斷的原操作查核與並發保護契約

基線為 `dev` `bae0103ce06aa4687835362fb9ca42bad1538133`（延續 `43d2e909` 的成果）。原卡 `FV1-PUBLISH` 保留原交付、排程器組裝與真實渠道外部驗收；本卡不改原卡或其候選，僅補足可獨立驗證的原操作查核入口、並發保護與測試覆蓋。

## 接回位置（供母卡 FV1-PUBLISH 整合）

1. **過期期限注入**：正式排程器在對逾時仍停留在 `DISPATCHING` 的分項啟動復原時，呼叫既有的 `PublicationService.claim_reconciliation(..., dispatch_stale_before=..., now=...)` 傳入截止時間（需附時區且不得晚於資料庫 `clock_timestamp()`）。一般 `PENDING` / `UNKNOWN` 查核繼續沿用不帶 `dispatch_stale_before` 的呼叫，絕不誤搶仍在途的 `DISPATCHING` 列。
2. **連接器唯讀查核契約**：外部寫入前先在 `TX1` 提交 `DISPATCHING`；交易外呼叫 `PublicationService.reconcile_publication(..., reconciliation_token=...)`。若中斷發生在保存回應之前（`reconciliation_token` 為 `None` 或空字串），`reconcile_publication` 依 `publication.read`（`SideEffect.READ`）與 `publication.update.lookup`（`business_key` 唯一查詢）執行唯讀查回（支援 `lookup_publication(tenant_id, business_key, now)` 或 `lookup(tenant_id, "publication.update", business_key)`），不再次呼叫 `submit_publication`。
3. **無可靠查回能力時之保守保留**：若連接器未宣告 `publication.read`（`READ` 副作用且有效授權／同意／可用性）或未宣告可靠的 `business_key` lookup，或未實作無 token 唯讀查詢（如標準 `OtaDelayedPublicationMock`），不猜測成功或失敗、不偽造 token、不重送寫入，改以 `Unknown` 回傳並由 `TX2` 保存為 `UNKNOWN`（保留原 `business_key` 與待查責任）。

## 正式狀態語意與並發不變條件

- **領取查核（`claim_reconciliation` + `claim_publication_reconciliation`）**：
  - `PENDING`：必須同時具備非空 `reconciliation_token` 與非空 `external_reference`，否則拒絕 `RECONCILIATION_CONTEXT_REQUIRED`。
  - `UNKNOWN`：不再要求必須已有 `reconciliation_token`，允許直接以原 `tenant_id` 與持久化 `business_key` 領取查核。
  - `DISPATCHING`：未提供 `dispatch_stale_before`、缺乏 `updated_at` 或 `updated_at > dispatch_stale_before` 時一律拒絕 `DISPATCH_IN_FLIGHT`；非法或晚於目前時間的截止值拒絕 `DISPATCH_STALE_BEFORE_INVALID`。Repository 以單一原子 `UPDATE ... WHERE tenant_id=%s AND id=%s AND revision=%s AND (... OR (status='DISPATCHING' AND %s::timestamptz <= clock_timestamp() AND updated_at <= %s::timestamptz))` 執行 CAS。
  - **並發復原與反搶占**：PostgreSQL `BEFORE UPDATE` 觸發器 `set_updated_at()` 於每次更新同步刷新 `updated_at := now()` 並遞增 `revision`。雙連線以同一 `expected_revision` 競爭時僅一方取得新 `revision`，另一方必得 `PUBLICATION_VERSION_CONFLICT`；勝出方提交後在交易外讀取期間，其他連線即使重用同一 `dispatch_stale_before` 亦因 `updated_at` 已刷新及 `revision` 變更而遭拒絕。
  - `NOT_STARTED` / `LIVE` / `FAILED` / `BLOCKED` 拒絕 `PUBLICATION_RECONCILIATION_NOT_ALLOWED`。
- **保存查核結果（`record_connector_result` + `observe_publication`）**：
  - **已知 `PENDING` vs `UNKNOWN`**：只有具備非空 `external_reference` 與 `reconciliation_token` 的 `Pending` 才轉 `PENDING`（同時清除暫時性 `failure_reason`）；不完整 `Pending` 降為 `UNKNOWN`（`INCOMPLETE_PENDING_CONTEXT`）。`Unknown` 轉 `UNKNOWN` 時，`observe_publication` 使用 `COALESCE(NULLIF(%s, ''), reconciliation_token, %s)`：有新 token 則寫入，無新 token 時保留既有非空 provider token 不被空字串覆蓋，僅在原值為 `NULL` 時落盤 `""` 以滿足 `0007` `publication_unknown_has_reconciliation` CHECK 約束；`UNKNOWN` 不可透過 `retry_failed_publication` 直接重送。
  - **保守失敗與轉 `LIVE` 證據**：僅當 `Failed` 具合法 `SideEffectDisposition` 與非空 `evidence_refs`（或本地送出前阻擋碼 `CAPABILITY_UNAVAILABLE` / `PUBLICATION_GUARD_REJECTED`）才寫入 `FAILED`/`BLOCKED`；缺乏證據的遠端 `Failed` 保守保存為 `UNKNOWN`。`Succeeded` 必須同時符合：`external_reference` 與既有紀錄不衝突、非空 `external_reference`/`observed_at`/`evidence_refs`、`str(source_revision) == str(desired_version)`，且 `not has_newer_live_publication(...)`，方才轉為 `LIVE`（並清除暫時 `failure_reason`）；否則保留原狀態與版本不覆寫。

## 驗證與退修證據表

於 `bae0103ce06aa4687835362fb9ca42bad1538133`（未修改產品碼前）重現舊版失敗；以下修正版於 Python 3.12.3（`/tmp/fv1-pub2-env/bin/python`）實跑，本 VM 無本地 PostgreSQL，DB 測試套件已確認語法、collection 與無連線跳過行為，實際 PostgreSQL 16 實跑待同版 hosted CI `db-repository-tests` 執行。

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| 領取後無 `reconciliation_token` 中斷查核且不新增寫入 | `services/publication/service.py`（`claim_reconciliation`、`reconcile_publication`）、`db/repository/publication_repository.py`（`claim_publication_reconciliation`、`observe_publication`） | `bae0103` 上執行 probe 拋 `PublicationError: RECONCILIATION_CONTEXT_REQUIRED`，執行 `test_reproduce_dispatch_crash_without_token_recovers_to_live_without_extra_write` 拋 `TypeError: unexpected keyword argument 'dispatch_stale_before'`（退出 1）→ 修正版依原 `tenant_id` 與 `business_key` 查回轉 `LIVE`，`write_calls == 1` | `/tmp/fv1-pub2-env/bin/python -m pytest -q tests/full_v1/publication/test_dispatch_recovery.py` → 7 passed, 0 skipped, exit 0（含 `test_reproduce_dispatch_crash_without_token_recovers_to_live_without_extra_write`） | 外部渠道採合成 `BusinessKeyPublicationConnector` 模擬；交易與資料表為記憶體模擬，實庫見下表 PG 項 |
| 有效在途保護、無可靠 lookup 保留 `UNKNOWN`、版本/證據檢查與五渠道局部復原 | `services/publication/service.py`（`_parse_instant`、`_has_reliable_business_key_lookup`、`_get_connector_method`、`record_connector_result`） | 涵蓋未到期／未來／naive cutoff 拒絕、並發雙搶占僅一方勝出、標準 `OtaDelayedPublicationMock`／撤權／錯標 `SideEffect.WRITE` 維持 `UNKNOWN`、版本不符或已有新版 `LIVE` 不轉 `LIVE`、晚到回應／派送拒絕、跨租戶拒絕與五渠道回歸 | `/tmp/fv1-pub2-env/bin/python -m pytest -q tests/full_v1/publication tests/publication_service_test.py tests/connector_contract_test.py` → 142 passed, 7 subtests passed, 0 skipped, exit 0；`/tmp/fv1-pub2-env/bin/python -m pytest -q tests --ignore=tests/db` → 1180 passed, 172 subtests passed, exit 0 | 未操作真實 OTA/PMS 或實際排程器 |
| 隔離 PostgreSQL 重連、雙連線並發競爭、RLS、CHECK 約束與五渠道續作 | `tests/db/full_v1_publication/test_dispatch_recovery.py`（4 項正式 DB 測試） | 本 VM 無 `ENG02_ADMIN_DATABASE_URL`，確認 `py_compile` 與 pytest 收集正常，無連線條件明確跳過 | `python3 -m py_compile services/publication/service.py db/repository/publication_repository.py tests/full_v1/publication/test_dispatch_recovery.py tests/db/full_v1_publication/test_dispatch_recovery.py`（exit 0）；`/tmp/fv1-pub2-env/bin/python -m pytest -q -rs tests/db/full_v1_publication/test_dispatch_recovery.py tests/db/full_v1_publication/test_channel_handoff.py tests/db/test_publication_workflow.py`（16 skipped, exit 0） | 隔離 PostgreSQL 實跑待同版 hosted CI `db-repository-tests` 執行並驗證 |
| 倉庫靜態與安全衛生檢查 | `scripts/validate_repository.py`、`scripts/eng09_preflight.py`、`scripts/check_secret_hygiene.py` | 全部通過，無 trailing whitespace 或未宣告變更 | `python3 scripts/validate_repository.py`、`python3 scripts/eng09_preflight.py --env-file .env.example --example`、`python3 scripts/check_secret_hygiene.py`、`git diff --check` → 均 exit 0 | 靜態與衛生檢查，不含執行期與外部驗收 |
