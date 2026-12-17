# 保留期限跟催與逾期查核（FV1-AGENCY-DEV-2）

- 母卡：FV1-AGENCY（保留原交付與外部驗收，本卡不改）。接回位置：以 `services/agency/hold_followup.py` 的 `HOLD_OPERATIONS`／`projection_version`／`plan_work`／`reconcile_work`／`is_actionable`／`persist_work`／`cancel_stale` 接入母卡的喚醒與查核流程。
- 基線：#43 `services/agency/itinerary_state.py` 的 `aggregate_itinerary`，為唯一分段狀態來源，本卡不改其行為。
- 審查基線：保留原 PR #64 候選 `e4eed076ef973db54a7f2d4410a2490feb05daf0` 與 Codex 退修紀錄；本版於 `antigravity2/fv1-agency-dev-2` 同步 `origin/dev`（`5890e49`）並沿 `e4eed076ef973db54a7f2d4410a2490feb05daf0` 接手完成退修（本機實測結果見 §0.7 表格）。

## 規則

| 時點（每段以自身 `hold_until`、`risk_at`） | 產生 |
| --- | --- |
| `now < risk_at` | 無；`next_wakeup` 回報下一個需重新投影的時點 |
| `risk_at <= now < hold_until` | 該段 `FOLLOWUP`（operation `agency.hold_followup`） |
| `now >= hold_until` | 該段 `CHECK`（operation `agency.hold_expiry_check`），僅查核原操作 |

- 各段獨立：四段中最早風險的段先產生跟催，其他已確認或較晚期限段不受影響。
- `contact_sent` 只寫入快照事實，`supply_confirmed` 固定為 false，不改變投影的 EXPIRED。
- 工作不執行任何外部動作（`external_side_effects=false`），實際訂位、取消、通知留母卡。

## 識別與去重

- 無歧義結構編碼：`WorkSpec._identity_canonical` 以固定序列 JSON 編碼 `[KEY_VERSION, operation, tenant_id, case_id, work_id, quote_id, item, origin_operation, observation_revision, hold_until(UTC), kind]`，避免使用者或分段欄位含 `|`、`:`、`"`、`\` 等分隔符時發生碰撞。
- `business_key = f"agency.hold.{kind.lower()}:v2:{sha256(_identity_canonical)}"`（符合 `specs/domain/common/identifiers.schema.json#/$defs/BusinessOperationKey` 格式與長度上限），`task_id = uuid5(NAMESPACE_URL, _identity_canonical)`。
- 完整範圍綁定：`WorkSpec.snapshot` 明確包含 `tenant_id`、`work_id`、`case_id`、`quote_id`、`kind`、`item`、`origin_operation`、`observation_revision`、`hold_until`、`run_at`、`contact_sent`、`supply_confirmed`、`external_side_effects`，`request_hash` 為其正規 JSON SHA-256。`spec_from_task` 會核對 `tenant_id`、`work_id`、`kind`、`contact_sent`、`supply_confirmed`、`external_side_effects`、`business_key` 與 `request_hash` 一致性。
- 寫入沿用 `execution_task` 的 `(tenant_id, operation, business_key)` 唯一約束；`persist_work` 遇 `psycopg.errors.UniqueViolation` 時，以 `(tenant_id, operation, business_key)` 回查勝者列，**僅當勝者存在且 `tenant_id`、`work_id`、`operation`、`business_key`、`request_hash` 完全一致時才回傳勝者**；若異內容則拋出 `IdempotencyConflict`，若查無對應列則重新拋出原 `UniqueViolation`（不吞錯）。

## 防倒退與失效

- **防版本倒退（`reconcile_work` / `plan_work` / `is_actionable`）**：
  - 由既有 `execution_task`（依同 `quote_id` 取每段最高 `observation_revision`）與選填權威投影版本 `authoritative: ProjectionVersion`（由 `projection_version(state)` 萃取）共同建立水位。
  - 同報價下，若傳入投影分段版本低於水位（例如 `rev1` 舊喚醒重播遇到已存在的 `rev2` 提前改期工作，或改期遠未來／已確認／已撤回且傳入 `authoritative`），該舊段**不得補建舊工作，亦不得把水位以上之新版工作標為 stale**；同時低於水位的殘留舊工作（如 `rev1`）仍可被列為 `stale` 清理。
  - 同報價同版本同 `hold_until` 下（未變動之 `HELD` 分段、同 `origin_operation` 與相同 `run_at`），對 `FOLLOWUP` 與 `CHECK` 皆採對稱時鐘倒退防護（`now < spec.run_at` 不撤銷既有有效工作）；若同 slot 已存在 `CHECK`，較早時鐘（`now < risk_at`）重播仍會保留 `CHECK` 並將已退位的 `FOLLOWUP` 標為 `stale`，亦不補建 `FOLLOWUP`。
  - 若傳入 `authoritative` 且其 `scope.quote_id != state.scope.quote_id`，舊報價重播回傳空建立與空撤銷（`([], [])`），不撤銷新報價工作。
- **跨報價與失效清理**：
  - `is_actionable` 先核對完整 scope（`tenant_id`、`work_id`、`case_id`、`quote_id`）及 `authoritative`，不符即回傳 `False`。
  - 當報價切換（如 `q1 -> q2`）或同報價觀察推進（改期、撤回、已確認、到期），舊工作列為 `stale`。
  - `cancel_stale` 先核對 DB 列 `request_hash` 與 scope 一致（不符拋出 `IdempotencyConflict`），僅取消 `NEW`／`READY`；已被領取的在途工作不改寫，回報 `left_in_flight` 並依賴執行前核對攔截。

## 尚缺接線（未宣稱耐久執行）

- 以 `next_wakeup` 驅動 `next_run_at` 的喚醒器與 worker 領取 `agency.*` operation 的 handler 尚未存在；本卡不另建記憶體排程。
- `origins`（分段到原操作識別）由呼叫端提供，投影本身無此欄位，缺值直接拒絕。
- **權威 `ProjectionVersion` 的持久化讀回接線**：跨報價切換（`q1 -> q2`）因 `quote_id` 不具內建單調序，呼叫端**一律須傳入**最新 `authoritative: ProjectionVersion`（即使 `q2` 現場已有有效工作亦然）；同報價下則可由既有 `execution_task` 提供單調版本水位，但若分段因改期至未來（尚無有效 `execution_task`）、已確認或已撤回而現場無新版有效工作列時，仍須由喚醒器／呼叫端自權威投影儲存層取得最新 `ProjectionVersion(scope, segment_revisions)` 傳入 `plan_work`／`reconcile_work`／`is_actionable`。本模組不另建投影儲存表，該接線留待母卡／執行接線層完成。
- 查核結果寫回投影的新觀察由母卡接入。

## §0.7 退修修復與驗收對照表

> 說明：本 VM 無本機 PostgreSQL（`ENG02_ADMIN_DATABASE_URL`／`DATABASE_URL` 未設定），`tests/db/full_v1_agency/test_hold_followup.py` 共 9 例於本機 `--collect-only` 驗證成立、執行時依 `tests/db/conftest.py` 略過（`9 skipped`），真實 PG 執行待 hosted CI `db-repository-tests` job 補驗。單元層對 `UniqueViolation` 的 stub 測試（`test_persist_work_unique_violation_enforces_winner_existence_and_hash`、`test_cancel_stale_rejects_mismatched_hash`）僅模擬 repository 回傳邊界，不作為 PG 並發驗收替代；正式 PG 雙連線索引鎖等待與唯一衝突驗收見 `tests/db/full_v1_agency/test_hold_followup.py`。

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 (`e4eed076ef973db54a7f2d4410a2490feb05daf0`) → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| Finding 1：舊喚醒 `rev1` 重播反向取消新版 `rev2`（含改期、撤回、亂序競爭） | `services/agency/hold_followup.py` (`ProjectionVersion`, `projection_version`, `plan_work`, `is_actionable`, `reconcile_work`)；`tests/full_v1/agency/test_hold_followup.py` (`test_stale_rev1_replay_does_not_recreate_or_cancel_rev2`, `test_stale_rev1_replay_cleans_only_superseded_work_below_watermark`, `test_reschedule_or_withdraw_with_authoritative_version_blocks_rev1_replay`, `test_out_of_order_multi_segment_and_clock_regression_protection`, `test_reconcile_rejects_cross_scope_existing`)；`tests/db/full_v1_agency/test_hold_followup.py` (`test_pg_cross_quote_invalidation_and_rev1_replay_preserves_rev2`) | 舊版 `e4eed076`: `aggregate_itinerary → plan_work → reconcile_work` 傳入 `rev1` 與 `[rev2]` 實得 `F1: [(1, 'FOLLOWUP')] [(2, 'FOLLOWUP')]`（補建 `rev1` 並反向標 `rev2` stale）。修正版：`reconcile_work` 回傳 `([], [])`（殘留 `rev1` 僅標 `rev1` 為 stale，保留 `rev2`），對 `FOLLOWUP` 與 `CHECK` 皆具對稱時鐘倒退防護，`authoritative` 亦阻斷無在途工作時之改期／撤回 `rev1` 重播 | `/tmp/fv1dev2-env/bin/python -m pytest -p no:cacheprovider -v tests/full_v1/agency` → exit `0`（`46 passed in 0.27s`）；`tests/db/full_v1_agency/test_hold_followup.py` `--collect-only` 含該案例（`9 skipped`） | 若舊喚醒無對應 `execution_task` 列（如改期遠未來／已撤回／跨報價切換），仍須由呼叫端傳入最新 `ProjectionVersion`（見「尚缺接線」）；PG 案例待 hosted CI `db-repository-tests` |
| Finding 2a：分隔符拼接識別碰撞 `(a, b\|c)` vs `(a\|b, c)` 等特殊字元 | `services/agency/hold_followup.py` (`WorkSpec._identity_canonical`, `business_key`, `task_id`, `identity_key`, `spec_from_task`)；`tests/full_v1/agency/test_hold_followup.py` (`test_delimiter_collision_segments_stay_distinct_and_match_contract`)；`tests/db/full_v1_agency/test_hold_followup.py` (`test_pg_delimiter_collision_segments_persist_and_trace_separately`) | 舊版 `e4eed076`: `F2a: planned= 2 unique_task_ids= 1 unique_keys= 1 reconcile_create= 1 ['a\|b']`。修正版：三組分隔符邊界案例皆產生相異 `business_key`（符合 `BusinessOperationKey`）與 `task_id`，`reconcile_work` 建立 2 筆並可完整 `spec_from_task` 還原 | `/tmp/fv1dev2-env/bin/python -m pytest -p no:cacheprovider -v tests/full_v1/agency` → exit `0`（`46 passed in 0.27s`）；`tests/db/full_v1_agency/test_hold_followup.py` `--collect-only` 含該案例 | PG 持久化與 `get_execution_task_by_business_key` 回查待 hosted CI `db-repository-tests` |
| Finding 2b：跨報價 `scope.quote_id`（`q1 -> q2`）未納入 `business_key` 與 `is_actionable` | `services/agency/hold_followup.py` (`WorkSpec._identity_canonical`, `WorkSpec.snapshot`, `is_actionable`, `reconcile_work`, `spec_from_task`)；`tests/full_v1/agency/test_hold_followup.py` (`test_cross_quote_scope_invalidates_old_work_and_prevents_replay`, `test_is_actionable_rejects_any_scope_mismatch`, `test_spec_from_task_rejects_mismatched_key_or_hash_or_facts`)；`tests/db/full_v1_agency/test_hold_followup.py` (`test_pg_cross_quote_invalidation_and_rev1_replay_preserves_rev2`) | 舊版 `e4eed076`: `F2b: same_key= True diff_hash= True is_actionable= True reconcile= ([], [])`。修正版：`business_key` 與 `task_id` 相異，`is_actionable` 回 `False`，`reconcile_work` 標示 `q1` 為 stale 並建立 `q2` | `/tmp/fv1dev2-env/bin/python -m pytest -p no:cacheprovider -v tests/full_v1/agency` → exit `0`（`46 passed in 0.27s`） | PG 跨報價取消與回查待 hosted CI `db-repository-tests` |
| Finding 3：`persist_work` 吞掉 `UniqueViolation` 並繞過同 key 異 hash 必拒契約 | `services/agency/hold_followup.py` (`persist_work`, `cancel_stale`, `_matches_stored_row`)；`tests/full_v1/agency/test_hold_followup.py` (`test_persist_work_unique_violation_enforces_winner_existence_and_hash`, `test_cancel_stale_rejects_mismatched_hash`)；`tests/db/full_v1_agency/test_hold_followup.py` (`test_pg_unique_violation_race_same_key_same_hash_returns_winner`, `test_pg_unique_violation_race_same_key_different_hash_rejected`, `test_pg_unique_violation_without_matching_business_key_raises`) | 舊版 `e4eed076`: `F3: diff_hash_ret= [{'id': 'winner-id', 'request_hash': '0'*64}] none_ret= [None]`。修正版：僅接受查得且 `request_hash` 與 scope 完全一致之勝者；異內容／異 `work_id` 拋 `IdempotencyConflict`，查無列重拋 `UniqueViolation` | `/tmp/fv1dev2-env/bin/python -m pytest -p no:cacheprovider -v tests/full_v1/agency` → exit `0`（`46 passed in 0.27s`）；PG 雙連線以 `pg_blocking_pids` 確定性等鎖與 PK 衝突案例已補齊並 collect（`9 skipped`） | 單元測試以 stub 邊界覆蓋；真實 PG 並發鎖與 `execution_repository` 實作整合待 hosted CI `db-repository-tests` |
| Acceptance 1：四段行程最早風險期限先跟催，其他已確認段不受影響 | `services/agency/hold_followup.py` (`plan_work`, `next_wakeup`)；`tests/full_v1/agency/test_hold_followup.py` (`test_before_risk_nothing_and_wakeup_is_earliest_risk`, `test_earliest_risk_followup_only_and_confirmed_segments_untouched`, `test_two_deadlines_are_independent`) | 舊版通過；修正版維持通過（含原 `#43` 19 例回歸） | `/tmp/fv1dev2-env/bin/python -m pytest -p no:cacheprovider -v tests/full_v1/agency` → exit `0`（`46 passed in 0.27s`） | 無外部排程／真實通知（屬母卡 `FV1-AGENCY`） |
| Acceptance 2：到期後僅產生原操作查核，聯絡已送不視為供應確認 | `services/agency/hold_followup.py` (`plan_work`, `WorkSpec.snapshot`)；`tests/full_v1/agency/test_hold_followup.py` (`test_exact_deadline_switches_to_check_only`, `test_contact_sent_is_not_supply_confirmation`) | 舊版通過；修正版維持通過（`supply_confirmed=False`, `external_side_effects=False`） | `/tmp/fv1dev2-env/bin/python -m pytest -p no:cacheprovider -v tests/full_v1/agency` → exit `0`（`46 passed in 0.27s`） | 實際供應商查詢與取消留母卡 `FV1-AGENCY` |
| Acceptance 3：相同重播或並發喚醒只建立一次有效工作，更新或撤回期限不觸發舊工作 | `services/agency/hold_followup.py` (`WorkSpec`, `reconcile_work`, `is_actionable`, `persist_work`, `cancel_stale`)；`tests/full_v1/agency/test_hold_followup.py` (`test_replay_is_deduplicated_and_deterministic`, `test_concurrent_wakeups_yield_one_key`, `test_reschedule_before_deadline_invalidates_old_work`, `test_withdrawn_or_confirmed_hold_does_not_trigger_old_work`, `test_followup_becomes_stale_at_deadline` 及 Finding 1 諸測試) | 舊版缺版本防倒退；修正版涵蓋單元並發／防倒退／改期／撤回全通過，並補齊 PG 並發案例 | `/tmp/fv1dev2-env/bin/python -m pytest -p no:cacheprovider -v tests/full_v1/agency` → exit `0`（`46 passed in 0.27s`）；`tests/db/full_v1_agency/test_hold_followup.py` `9 skipped` | PG 並發寫入與在途鎖留待 hosted CI `db-repository-tests` |
| Acceptance 4：沿用既有投影與耐久介面，合成與隔離 DB 可回查原操作識別 | `services/agency/hold_followup.py` (`persist_work`, `cancel_stale`, `spec_from_task`, `HOLD_OPERATIONS`)；`tests/db/full_v1_agency/test_hold_followup.py`（9 例含租戶隔離、origin 回查與 PG 衝突測試） | 舊版在分隔符與衝突路徑有漏洞；修正版補齊完整回查與一致性驗證 | `/tmp/fv1dev2-env/bin/python -m pytest -p no:cacheprovider -q tests --ignore=tests/db` → exit `0`（`961 passed, 307 warnings`）；`python3 scripts/validate_repository.py` → exit `0`；`python3 scripts/check_secret_hygiene.py` → exit `0`；`python3 scripts/eng09_preflight.py --env-file .env.example --example` → exit `0`；`node tests/prototype-regression.cjs` → `18/18` exit `0`；`node tests/workbench_frontend_test.cjs` → `11/11` exit `0`；`tests/db/full_v1_agency/test_hold_followup.py` → `9 collected / 9 skipped` | 本機無 Postgres，隔離 DB 9 例待 hosted CI `db-repository-tests` |
