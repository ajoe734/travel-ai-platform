# FV1-IMPROVEMENT-COST-DEV-4 通知派送耗用歸屬與業務費分離

- **母卡**：`FV1-IMPROVEMENT-COST`（保留原交付、真實渠道接線與最終外部驗收；本卡不改原卡或其候選）
- **基線 SHA**：`11bbcd46addd0714c9c087d87117c3e5930a555d`（最新 `origin/dev`，已包含 `165c8994db83a0775ef0a31606794b228176b977`、`5f6df69380d096b98b37594a277af88dd332ca6c` 與 `103f9aee939b3452ff6d52afec014e9c753cb330`）
- **接回位置**：母卡 `FV1-IMPROVEMENT-COST` 整合通知成本收集器與真實渠道／供應商帳務回執時，直接呼叫 [services/billing/results.py](../../../services/billing/results.py) 的 `record_notification_usage_cost`（或帶完整核實參數的 `record_usage_cost`），並以既有的 `charge_result(kind="NOTIFICATION_DELIVERED")` 計收送達業務費。
- **邊界**：只讀 [services/delivery/receipt_replay.py](../../../services/delivery/receipt_replay.py)，不改入站、ops、migration 或真實渠道；不建第二套帳本，也不雙寫。

## 契約規範

### 1. 通知派送耗用核對（`record_notification_usage_cost` / `record_usage_cost`）

- 呼叫端須在 `app_role` 的 `READ COMMITTED` 租戶交易內執行（`tenant(conn)` 驗證）。
- 所有 `cost_kind == "MESSAGE"` 的耗用（或任何傳入 `notification_id` / `attempt_id` / `usage_source` 的呼叫）一律強制核實；未帶核實參數的 `MESSAGE` 直寫會以 `ValueError` 拒絕，非 `MESSAGE` 類別帶通知參數亦拒絕。
- `_verify_notification_dispatch` 核對鏈：
  1. 正規化 `notification_id`、`attempt_id`、`work_id`（選填）為標準 UUID 字串。
  2. `_usage_source` 驗證 `usage_source` 為 mapping，僅允許 `connector_account_id`、`environment`、`producer`（及可選 `tenant_id`，若提供必須與交易租戶一致），再經 `_expected_source` 檢查格式與環境值域。
  3. 唯讀呼叫正式 `replay_notification(conn, tenant_id=store, notification_id=notification)`，重驗同租戶 `RESULT`/`DISPATCH` outbox 序列、持久化 `execution_attempt`、任務快照歸屬與「確定失敗才可補送」等不變條件。
  4. 驗證 `attempt_id` 確實存在於 `replay.state.attempts`；排除同租戶跨通知錯接 attempt、未派送 `PENDING` 通知與 `RECONCILE`/`VERIFY` 非派送嘗試。
  5. 回查 `outbox_event`（`aggregate_type='notification'`、`event_type='DISPATCH'`、`schema_version='v1'`）並確認該 `attempt_id` 對應唯一事件，再驗證 `usage_source` 與事件預期來源逐欄相符。
  6. 回查持久化 `execution_attempt` JOIN `execution_task`，核對 `attempt_kind='DISPATCH'`、`operation='notification.send'`、`kind='ACTION'`、`request_hash` 相符、`request_snapshot->'notification_id'` 吻合（若快照含來源欄位亦須一致），取得權威 `verified_work` 與 `started_at`。
  7. 若呼叫端另傳 `work_id`，須與 `verified_work` 一致；`observed_at` 不得早於 `started_at`。
- 派送次數不會自行推定供應商耗用數量、金額或送達狀態：`quantity`、`unit`、`observed_at`、`manual_remediation` 均須由可信收集器明確傳入，且 `amount_minor_units` 為 `None` 時不得攜帶幣別／尺度。

### 2. 單一帳本、去重、補正與業務費分離

- 沿用既有 `billing_repository.record_operational_cost` 寫入 `operational_cost_record`（業務鍵 `usage:{usage_id}`）。
- 通知耗用的 `request_hash` 綁定 `[work, usage, cost_kind, unit, quantity, notification, attempt, task_id, connector_account_id, environment, producer]`；因此同一 `usage_id` 跨交易重播（含大寫或去連字號 UUID 別名）命中同一列，但重用到另一通知或另一 attempt 會觸發 `IdempotencyConflict`。
- 兩次派送（首次失敗後補送）若有各自的供應商耗用證據，使用各自 `usage_id` 與 `provider_usage_ref` 寫入兩筆紀錄，`evidence` 保留 `work_id`、`usage_id`、`notification_id`、`attempt_id`、`task_id` 與 `source`。
- 尚無正式金額時保留 `cost_status='INCOMPLETE'`（金額、幣別、尺度皆 `NULL`），後續取得供應商正式金額時以同一 `usage_id`（相同核實身分與時間 `>=` 原紀錄）追加 `business_key='usage:{usage_id}:final'`、`supersedes_cost_id=<原列 id>` 的 `ACTUAL` 紀錄；跨期時閉期仍保留缺價，補正期及同期間僅計有效成本並保留補正鏈。
- 業務費仍由 `charge_result(kind="NOTIFICATION_DELIVERED")` 經 `replay_notification` 核對：`UNKNOWN`、`ACCEPTED`、`FAILED`、未歸屬或隔離回執皆拒絕；補送確認 `DELIVERED` 及重複 `DELIVERED`/`READ` 回執只形成一筆 `business_fee_charge`（`result:NOTIFICATION_DELIVERED:{notification_id}`），且不混入 `operational_cost_record` 或改善指標 `known_cost`。
- 當同一通知存在多筆已核實的 `DELIVERED` 回執（包含同一交易 `received_at DEFAULT now()` 同時戳且晚到回執 UUID 較小的重複回執），`_delivery` 仍先執行正式 `replay_notification` 並確認狀態為 `DELIVERED`、無隔離與未歸屬回執；僅在已入帳的 `business_fee_charge.evidence->>'receipt_id'` 仍屬於本次重播核實且存在於該租戶 `inbox_event` 的 `DELIVERED` 回執集合時沿用原 `receipt_id`（並從 `inbox_event` 重讀 `received_at`）。若原紀錄不存在或 `receipt_id` 不在核實集合內則退回排序首筆，下游 `contract_at`、`rate_for`、`usage_position`、`request_hash` 與 `record_business_fee` 的契約及內容衝突檢查全部保留。
- 單純重讀（`replay_notification`、`read_details`、`export_json`、`build_store_sources`、`cost_summary_by_outcome`、`calculate_periods`）不新增任何耗用或業務費。

## 驗收與證據對照

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| 1. 正式通知重播核對同租戶通知、持久化 `DISPATCH`、所屬 `Work` 與可信耗用來源，錯配或無法歸屬不得入帳 | [services/billing/results.py](../../../services/billing/results.py)（`_verify_notification_dispatch`、`_usage_source`、`record_usage_cost`、`record_notification_usage_cost`）；[test_notification_usage.py](../../../tests/full_v1/billing/test_notification_usage.py)；[test_notification_usage_replay.py](../../../tests/db/full_v1_improvement/test_notification_usage_replay.py) | 舊版 `record_usage_cost` 允許無通知重播驗證直接以 `work_id` 寫入 `MESSAGE` 成本 → 修正版拒絕未核實 `MESSAGE`、同租戶兩通知互換 attempt、竄改 outbox、錯配 `work_id`／來源、`RECONCILE` 嘗試、早於派送時間、非終態 `Work` 與跨租戶呼叫，皆零寫入 | `pytest tests/full_v1/billing/test_notification_usage.py -v` 退出 0（3 passed）；`pytest tests/full_v1/billing tests/full_v1/improvement -q` 退出 0（485 passed, 2 warnings） | 正式 PG `StoreSession` 與 RLS 實跑待 hosted CI `db-repository-tests` |
| 2. 同一耗用跨交易重播不增加成本，兩次派送有各自耗用證據時兩筆均可追查，單純重讀與查核不新增耗用 | 同上，`request_hash` 綁定 `notification_id`、`attempt_id`、`task_id` 與來源；沿用 `billing_repository.record_operational_cost` 鎖定 `usage:{usage_id}` 與 `provider_usage_ref` | 修正版於單元測試驗證兩次派送各自可追查、UUID 別名重播同列、重用 `usage_id` 到另一 attempt 衝突、唯讀重播不新增筆數 | 同上單元回歸通過（exit 0）；`pytest tests/db/full_v1_improvement/test_notification_usage_replay.py -v` 退出 0（3 collected, 3 skipped） | 跨連線交易重播與 advisory lock 待 hosted CI PG 實跑 |
| 3. `ACCEPTED` 或失敗不能收送達結果費，補送後確認 `DELIVERED` 及重複回執只形成一筆通知業務費 | 既有 [services/billing/results.py](../../../services/billing/results.py)（`_delivery`、`charge_result`）與 [test_notification_usage.py](../../../tests/full_v1/billing/test_notification_usage.py)、[test_notification_usage_replay.py](../../../tests/db/full_v1_improvement/test_notification_usage_replay.py) | 舊版 `a59f46f39f81a921e19e37b69418cf245c07213b`：`_delivery` 每次依 `ORDER BY received_at, id LIMIT 1` 重挑，同時戳重複 `DELIVERED` 且第二筆 UUID 較小（`...0002` → `...0001`）時最小重現 exit 1，拋 `IdempotencyConflict: business fee key was replayed with different contract or charge content` → 修正版（本輪 PR #377 新候選，見 handoff `CANDIDATE_SHA`）：`len(rows) > 1` 時沿用已核實原收費 `evidence->>'receipt_id'`，最小重現 exit 0 回傳原 `fee_1`（`receipt_id=...0002`），一筆費用與成本不變，契約衝突／未歸屬回執／竄改 `receipt_id` 皆仍被拒 | 最小重現 `/tmp/fv1-billing-dev5-env/bin/python -c`（舊 exit 1 → 新 exit 0）；`pytest -p no:cacheprovider -v tests/full_v1/billing/test_notification_usage.py` exit 0（4 passed）；`pytest -p no:cacheprovider -q tests/full_v1/billing tests/full_v1/improvement tests/db/full_v1_improvement/test_notification_usage_replay.py` exit 0（486 passed, 4 skipped, 2 warnings） | 正式 PG 同交易同時戳逆序 UUID 回歸與 `business_fee_charge` 鎖定待 hosted CI `db-repository-tests` |
| 4. 無正式金額保留 `INCOMPLETE`，正式補正後改善指標僅列有效成本並保留來源與補正鏈，跨租戶不可讀寫 | [services/billing/results.py](../../../services/billing/results.py)、[test_notification_usage.py](../../../tests/full_v1/billing/test_notification_usage.py)（接 `reconcile`／`audit_usage`）、[test_notification_usage_replay.py](../../../tests/db/full_v1_improvement/test_notification_usage_replay.py)（接 `read_details`、`export_json`、`cost_summary_by_outcome`、`build_store_sources`、`calculate_periods`） | 修正版單元測試確認缺價保留 `INCOMPLETE`（總額 `None`、已知金額另列），補正後 `reconcile` 僅列有效 `ACTUAL` 並保留 `supersedes` 鏈；跨租戶呼叫被拒 | 同上單元回歸通過（exit 0）；`pytest -p no:cacheprovider -q tests/db/full_v1_improvement/test_notification_usage_replay.py tests/db/full_v1_billing tests/db/full_v1_improvement` 退出 0（140 skipped, 2 warnings） | 同期間／跨期間 PG `calculate_periods` 與 `app_role` RLS 隔離待 hosted CI |
| 5. 同一候選通過獨審與適用 CI，附正式 PostgreSQL 實跑結果及略過清單，保留母卡渠道整合與最終驗收 | 本文件與 PR #377 候選 SHA（以 handoff 的 `CANDIDATE_SHA` 為準） | 僅變更 `write_scopes` 內四檔；`py_compile`、`validate_repository.py`、`git diff --check` 與離線單元／回歸均通過 | `python3 scripts/validate_repository.py` 退出 0（12 original verified, 1177 links checked, 5 JS checked）；`git diff --check` 退出 0 | 本機 VM 未設 `ENG02_ADMIN_DATABASE_URL`／`DATABASE_URL` 且不得啟動 Docker Compose，DB 測試於本機略過，待 Codex 同版獨審與 hosted CI 補驗 PG |

## 本機驗證紀錄

### 舊候選退修重現（`a59f46f39f81a921e19e37b69418cf245c07213b`，PR #377）

- Codex 同版獨審退修驗收 3：同交易重複 `DELIVERED`（`received_at DEFAULT now()` 固定）且晚到 UUID 較小時，`_delivery` 以 `ORDER BY received_at, id LIMIT 1` 改選較小 UUID，導致 `request_hash` 變更並在 `record_business_fee` 拋 `IdempotencyConflict`。
- 本機重現命令：`/tmp/fv1-billing-dev5-env/bin/python -c`（沿 `_SyntheticNotificationDB` 與 `_FakeBillingRepo`，`attempt_2` 依序追加同時間戳 `BASE_TIME+20s`、`00000000-0000-4000-8000-000000000002` 與 `00000000-0000-4000-8000-000000000001` 的 `DELIVERED` 回執並各呼叫 `charge_result`）→ exit `1`（`IdempotencyConflict: business fee key was replayed with different contract or charge content`）。

### 新候選驗證（本輪修正版，SHA 見 handoff `CANDIDATE_SHA`）

- 執行環境：`/tmp/fv1-billing-dev5-env/bin/python`（Python 3.12.3、pytest 8.3.4、psycopg 3.2.3）；本機未設 `ENG02_ADMIN_DATABASE_URL`／`DATABASE_URL`，亦依 VM 限制不啟動 Docker Compose、dev server 或 Playwright。
- 同一最小重現命令（固定 `inbox_id` 為 `...0002` 再 `...0001`，同 `received_at=BASE_TIME+20s`）→ exit `0`（兩次皆回傳相同費用 ID 與 `receipt_id=00000000-0000-4000-8000-000000000002`）。
- `/tmp/fv1-billing-dev5-env/bin/python -m py_compile services/billing/results.py tests/full_v1/billing/test_notification_usage.py tests/db/full_v1_improvement/test_notification_usage_replay.py` → exit `0`。
- `/tmp/fv1-billing-dev5-env/bin/python -m pytest -p no:cacheprovider -v tests/full_v1/billing/test_notification_usage.py` → exit `0`，`4 passed`（含新增 `test_same_timestamp_duplicate_delivered_smaller_uuid_replays_original_fee`）。
- `/tmp/fv1-billing-dev5-env/bin/python -m pytest -p no:cacheprovider -q tests/full_v1/billing tests/full_v1/improvement tests/db/full_v1_improvement/test_notification_usage_replay.py` → exit `0`，`486 passed, 4 skipped, 2 warnings`（`jsonschema.RefResolver` 既有 deprecation warning；4 PG 測試因無 DB URL 略過）。
- `/tmp/fv1-billing-dev5-env/bin/python -m pytest -p no:cacheprovider -q tests/db/full_v1_improvement/test_notification_usage_replay.py tests/db/full_v1_billing tests/db/full_v1_improvement` → exit `0`，`140 skipped, 2 warnings`（含新增 `test_same_timestamp_duplicate_delivered_smaller_uuid_keeps_original_fee_and_costs`；因 `ENG02_ADMIN_DATABASE_URL/DATABASE_URL` 未設定略過）。
- `python3 scripts/validate_repository.py` → exit `0`（`Repository checks: passed`，12 original files verified，1177 local documentation links checked，5 JavaScript scripts checked）。
- `git diff --check` → exit `0`。
- 單元測試邊界說明：[test_notification_usage.py](../../../tests/full_v1/billing/test_notification_usage.py) 僅模擬 DB wire 與 `services.billing.results.repo` repository 邊界，實際執行 `receipt_replay.replay_notification`、`results.record_notification_usage_cost`、`results.charge_result`、`reconciliation.reconcile` 與 `audit.audit_usage` 邏輯；正式 PostgreSQL schema、trigger、FK、RLS 與 `StoreSession` 行為以 [test_notification_usage_replay.py](../../../tests/db/full_v1_improvement/test_notification_usage_replay.py) 於 hosted CI `db-repository-tests` 實跑為準。
