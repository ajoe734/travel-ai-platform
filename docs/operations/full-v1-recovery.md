# Full V1 隔離 PostgreSQL 備份還原與重啟查核順序演練

本文件對應開發任務 `FV1-RECOVERY-DEV-2`，接續 [PR #32（FV1-RECOVERY-DEV）](../../tests/db/full_v1_recovery/test_affected_operations.py) 並將可獨立驗證的備份還原與重啟查核演練接回原卡 `FV1-RECOVERY`。

> [!IMPORTANT]
> 本演練**僅使用本機隔離且具明確標記的合成演練資料庫**執行實際 `pg_dump` / `pg_restore` 與資料庫交易驗證；外部訂位、退款、OTA 發布與通知通道一律使用合成模擬。原卡 `FV1-RECOVERY` 仍須補齊四項前置（`FV1-EXECUTION`、`FV1-DELIVERY`、`FV1-AFTERCARE`、`FV1-PUBLISH`）與完整業務接續及真實外部環境驗收，本文件不得取代原卡外部驗收。

## 隔離環境一次性準備

在允許執行 PostgreSQL 16 與 `pg_dump`／`pg_restore` 的獨立測試環境（限制 `127.0.0.1`，無 `PG*` 或 `*DATABASE_URL` 環境變數）準備**兩個全新的可拋棄空庫**與非管理員 `app_role` 登入帳號：

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r db/requirements.txt

export FV1_RECOVERY_PORT=5432
export FV1_RECOVERY_SOURCE_DB="fv1_rec_src_$(python -c 'import secrets; print(secrets.token_hex(8))')"
export FV1_RECOVERY_TARGET_DB="fv1_rec_dst_$(python -c 'import secrets; print(secrets.token_hex(8))')"
read -rsp '隔離叢集 postgres 密碼 ' FV1_RECOVERY_ADMIN_PASSWORD
export FV1_RECOVERY_ADMIN_PASSWORD
export FV1_RECOVERY_APP_PASSWORD="$(python -c 'import secrets; print(secrets.token_hex(24))')"
export FV1_RECOVERY_ISOLATED_CONFIRMED=yes
export FV1_PROVIDER_MODE=offline

PGPASSWORD="$FV1_RECOVERY_ADMIN_PASSWORD" psql -X -v ON_ERROR_STOP=1 \
  -h 127.0.0.1 -p "$FV1_RECOVERY_PORT" -U postgres -d postgres \
  -v src="$FV1_RECOVERY_SOURCE_DB" \
  -v dst="$FV1_RECOVERY_TARGET_DB" \
  -v login="${FV1_RECOVERY_SOURCE_DB}_app" <<'SQL'
\getenv pw FV1_RECOVERY_APP_PASSWORD
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'app_role') THEN
        CREATE ROLE app_role NOLOGIN NOINHERIT;
    END IF;
END
$$;
CREATE ROLE :"login" LOGIN PASSWORD :'pw';
GRANT app_role TO :"login";
CREATE DATABASE :"src" TEMPLATE template0;
COMMENT ON DATABASE :"src" IS 'FV1-RECOVERY-DEV-2 disposable source';
CREATE DATABASE :"dst" TEMPLATE template0;
COMMENT ON DATABASE :"dst" IS 'FV1-RECOVERY-DEV-2 disposable target';
SQL
```

請勿提交、印出或於日誌保留上述密碼；不得對正式資料庫、共用叢集或含既有資料的資料庫加上上述標記。

## 執行演練與拒絕邊界

```bash
python3 scripts/full_v1_recovery.py
```

[scripts/full_v1_recovery.py](../../scripts/full_v1_recovery.py) 在連線與異動任何資料前會執行以下強制拒絕檢查：

1. **設定與網路隔離（`configuration`、`offline`）**：
   - 拒絕未設定 `FV1_RECOVERY_ISOLATED_CONFIRMED=yes` 或 `FV1_PROVIDER_MODE != offline`。
   - 拒絕任何 `PG*` 或 `*DATABASE_URL` 共用環境變數，避免誤連非演練資料庫。
   - 強制來源庫名符合 `fv1_rec_src_[0-9a-f]{16}`、還原目標庫名符合 `fv1_rec_dst_[0-9a-f]{16}`，且兩者不可相同。
   - 固定連線 `127.0.0.1`，並以 `sys.addaudithook(offline)` 封鎖 Python 端的 DNS 與 socket 外連。
   - 要求管理員與應用角色密碼皆非空且互不相同，錯誤訊息絕不輸出密碼原文。
2. **資料庫標記與空庫保護（`validate_isolation`、`pg_restore_target`）**：
   - 檢查來源庫 `COMMENT ON DATABASE` 為 `FV1-RECOVERY-DEV-2 disposable source`、還原目標庫為 `FV1-RECOVERY-DEV-2 disposable target`，且 `pg_database.oid` 不同。
   - 檢查來源庫與目標庫於遷移／還原前皆無任何使用者 relation，拒絕覆蓋既有資料；來源庫並取得專屬 advisory lock（`41922`）防止併發撞庫。
   - 驗證應用登入帳號為非管理員（非 superuser / bypassrls / createrole / createdb）且具 `app_role`（`NOLOGIN`）成員身分。

## 演練流程、查核順序與實測／模擬邊界

現行演練共 14 個有序步驟，依 [正式腳本](../../scripts/full_v1_recovery.py) 的 `STEP_NAMES` 排列。`StepRecorder` 在 `steps` 逐項記錄 `step`、`status` 和 `elapsed_ms`。成功報告的 `summary` 須為 `total_steps=14`、`passed=14`、`failed=0`、`skipped=0`，且每一步均為 `passed`。

1. `validate_isolation` 核對前述雙庫標記、空庫、角色與來源鎖。
2. `migrate_source` 以 [db/migrate.py](../../db/migrate.py) 套用全部正式遷移，核對版本與名稱。
3. `seed_synthetic_operations` 寫入雙租戶合成資料。
   - 建立兩個 `environment='TEST'` 的合成租戶（`tenant_a`、`tenant_b`），確認庫內無任何 `PRODUCTION` 租戶。
   - `tenant_a` 透過正式入口建立四項本地狀態為 `UNKNOWN` 的操作（訂位 `booking.create`、退款 `refund`、發布 `publication.update`、通知 `notification.send`），並同時建立兩項外部審核中（`PENDING`）的獨立操作（退款 `rehearsal:refund:pending`、渠道發布 `ota-review`）。
   - `tenant_b` 建立對照資料，並刻意重用相同退款 `business_key`（`rehearsal:refund:unknown`）驗證跨租戶隔離。
   - 兩租戶各以獨立契約版本寫入一筆計費，共用 `rehearsal:billing:enterprise-usage`。
4. `snapshot_source` 以唯讀 `app_role` 保存各租戶追蹤表筆數、業務鍵、ID 與狀態，關閉來源連線。
5. `pg_dump_backup` 等來源程序退出後，以 `pg_dump --format=custom --no-owner` 備份。
6. `pg_restore_target` 再查目標標記與空庫，以 `pg_restore --exit-on-error --single-transaction --no-owner` 還原。
7. `verify_restore_counts_and_keys` 比對 `schema_migrations`、各租戶追蹤表筆數與鍵值快照，須與來源一致。
8. `verify_rls_and_affected_operations` 唯讀查核還原後的租戶隔離與受影響操作。
   - 沿用 `#32` 的 [ops_repository.affected_operations](../../db/repository/ops_repository.py) 與 `operational_alerts`（`app_role` + `read_only=True` + `tenant_transaction`），確認可正確區分 `UNKNOWN` 與 `PENDING`，且雙租戶互相不可見。
9. `verify_billing_restore_and_replay` 在目標庫驗證計費歷史與重播。
   - 分別切換兩租戶的 `tenant_transaction`，用 `app_role` 僅按同一 `business_key` 查 `business_fee_charge`，不加租戶篩選，各只可見自己的一筆。核對 `billing.tenant_a` 與 `billing.tenant_b` 的 `fee_id`、`contract_version_id` 各自不同，幣別皆為 TWD，`amount_minor_units` 分別為 500、750。
   - 以租戶 A 呼叫 `billing_repository.record_business_fee`，同鍵同內容須回傳原計費 ID。保留原鍵、金額加 1 重播須拋出 `IdempotencyConflict`。另開連線確認仍只有原 ID 與原金額的一筆紀錄。
   - 核對 `billing.replay` 的 `replay_same_content_kept_original`、`replay_conflicting_content_rejected`、`original_unchanged_after_conflict` 皆為 `true`。演練結束再逐租戶比對 `restored_fee_id`、`final_fee_id` 與原 ID，以及 `restored_amount_minor_units`、`final_amount_minor_units` 與原金額，確認歷史未被覆寫或重複計費。
10. `verify_conversation_projection_restore_and_replay` 在目標庫驗證正式對話收件投影的還原與重播。
    - `seed_synthetic_operations` 已以正式 [services.conversations.ingress.receive_verified_text_inbound](../../services/conversations/ingress.py)（`canonical_projection=True`）在同一主線為 `tenant_a`、`tenant_b` 各建立兩筆不同內容的對話收件（各自獨立的 `CONVERSATION_SOURCE_EVENT_ID`／`_2`）；兩租戶刻意共用同一 `CONVERSATION_ACCOUNT_ID`，僅以 `tenant_id` 區分。
    - 還原後依 `sequence` 排序逐筆核對兩則訊息的 `conversation_event`（`thread_id`、`session_id`、`inbox_id`、依序 `sequence`／`channel_sequence` 各為 1、2、內容摘要）與 `inbox_event`（`processing_status=PROCESSED`）的完整身分與來源庫一致；另核對 `channel_conversation`、`channel_session` 的 `external_ref`／`provider_ref` 實際綁定未被改值，以及對應 `outbox_event` 的 `dispatch_attempts=0`、`published_at IS NULL`（未派送）；並在不加 `tenant_id` 篩選下按共用帳號與各自來源識別碼查詢，確認兩租戶各自僅查見自己的一筆，證明僅靠 RLS 隔離。
    - 以新連線分別對 `tenant_a`、`tenant_b` 的兩則訊息各自的來源事件重播兩次（每租戶共 4 次），皆須回傳 `DUPLICATE` 且 `inbox_event_id` 與原收件相同；重播後主線事件完整身分、兩種序號、內容摘要、room/session 綁定與對應 `outbox_event`（依 `thread_id`）的 `id` 集合及派送狀態皆與原收件時相同，證明無新增 canonical event、重複回覆派送或外部派送。
    - 核對 `conversation.replay` 的 `replay_outcomes`（兩租戶各為長度 4 的清單，皆為 `"DUPLICATE"`）、`replay_kept_original_no_new_event`、`replay_no_duplicate_dispatch`、`cross_tenant_isolated` 皆為布林 `true`。
11. `restart_reconcile_first_check` 重啟後先查核未知結果。
    - 僅連線目標庫並建立全新 [FulfillmentService](../../services/fulfillment/service.py) 與 [PublicationService](../../services/publication/service.py) 實例。
    - 先驗證四類操作的防重送保護（`dispatch_booking`、`claim_new_task_for_dispatch`、`submit_refund_to_original_collector`、`release_refund_reservation`、`retry_failed_publication`、`send_notification` 均不得重送或誤釋放）。
    - 對四項 `UNKNOWN` 先執行唯讀查核（`READ` lookup）：訂位轉 `DONE`/`COMPLETED`、退款轉 `SUCCEEDED`（付款餘額更新為 `captured=1000, refunded=300, reserved=200`）、渠道發布轉 `LIVE`、通知轉 `DONE`；同時兩項外部審核中（`PENDING` 退款與 `PENDING` 發布）維持獨立 `PENDING` 狀態。
12. `restart_replay_1` 第一次重播，確認已查核的操作不再發起外部寫入。
13. `restart_replay_2` 再次重播，確認重複執行仍無新增外部寫入。
14. `verify_invariants_and_tenant_b` 核對四類未知操作重啟後首筆呼叫皆為 `READ`，重啟與兩輪重播各為零次 `WRITE`。六筆原操作各只寫入一次，租戶 B 的筆數與鍵值快照不變。

### 跨程序與失敗紀錄

來源程序由 `spawn` 啟動，完成遷移、合成寫入及快照後結束。主程序等候來源程序退出，再執行備份、還原和查核。兩者只交換演練資料、識別碼、快照和模擬供應商帳本，服務實例、連線與鎖不沿用。報告以 `processes.source` 和 `processes.reconciliation` 記錄兩個 PID。此範圍未涵蓋作業系統重開機或正式應用部署。

成功時 stdout 輸出 JSON。步驟內發生例外時 stderr 先列出 JSON 統計，再列出錯誤，程序以非零碼結束。失敗後未執行的步驟計為 `skipped`，耗時為零。`total_elapsed_ms` 是各步驟實測時間總和，不含程序啟動時間。連線前的設定拒絕只輸出錯誤。Hosted CI 在 `db-repository-tests` 的完整演練案例旁保留各步驟耗時、計數及 PID，不輸出密碼或業務內容。

### 資料庫實測與供應商模擬區分

| 類別 | 涵蓋元件 | 證明範圍 | 不得因此宣稱 |
|---|---|---|---|
| **資料庫實測（`database`）** | `db/migrate.py`、`billing_repository`、`pg_dump`/`pg_restore`、`app_role` RLS、`ops_repository`、正式 repository 與 `FulfillmentService`/`PublicationService` 交易／租約／狀態機 | 隔離備份還原、租戶隔離、原 `business_key` 保留、重啟防重送與狀態收斂之持久化行為 | 正式環境叢集效能或人工維運演練已完成 |
| **供應商模擬（`provider_mock`）** | `ExperienceReservationMock`、`OtaDelayedPublicationMock`、`SyntheticRefundCollectorMock`、`SyntheticNotificationMock` | 模擬外部逾時／審核中時本地重啟會先查核且不重複發起模擬寫入 | 真實訂位系統、金流、OTA 或簡訊閘道授權與行為已接通 |

## FV1-RECOVERY-CANARY-DEV-16 現行驗收與歷史分界

下方 #73、跨程序基線與母卡 `bf3e7891935a6edf84b05060e5a97e50c7f314cc` 等十二步紀錄保留當時的版本、耗時及結果，不能證明現行計費步驟通過。

| 驗收項 | 依據、重現與核對方式 | 證據與限制 |
| --- | --- | --- |
| 步數與順序 | 基線 `546e535bcceac6506344c27d5cb8efa65405ba9a` 的現行段落仍寫 12 步，缺第九步。[離線測試](../../tests/full_v1/ops/test_recovery_runbook_steps.py) 對照 `STEP_NAMES`，以 `python3 -m pytest -q tests/full_v1/ops/test_recovery_runbook_steps.py -k current_rehearsal` 在舊手冊重現，退出 1 | 修訂後核對每項編號與名稱，另驗漏步、重複、錯序及舊步數。離線檢查不執行資料庫 |
| 計費與重啟 | [完整演練](../../tests/db/full_v1_recovery/test_restore_rehearsal.py) 的 `test_full_backup_restore_and_restart_reconciliation_rehearsal` 核對第九步及最終報告 | 核對候選同版 hosted PG16 `db-repository-tests` 該例為 `PASSED` 及上方十三步統計。略過、缺報告或舊版通過均不得認列 |

本卡 handoff 與 PR 記錄候選 SHA、離線測試、ops 回歸及 repository 檢查結果。由 Claude2 獨審同版候選，合併後將 PR、merge SHA 和同版演練 job 接回 `FV1-RECOVERY-CANARY` 的 UCV-12 復原證據。真實交易、供應商及現場驗收仍由原卡處理。

## 接手驗證（AI Collaboration Guide §0.7）

保留 [#73](https://github.com/ajoe734/travel-ai-platform/pull/73) 的 `d7ed48e35b2c246ce29b431cdcc6bae5aa3f5fb9` 歷史。該版 [DB 工作](https://github.com/ajoe734/travel-ai-platform/actions/runs/50074847745/job/154379657535) 的 22 項專項通過，僅重建服務實例。以下以 `8defd25b7d69e42dc5879886817e584eef05fef2` 為跨程序驗證基線。最終版另由候選 SHA 對應的 CI 核對。

| 驗收項 | 依據與修正 | 舊版與本版結果 | 命令與證據 | 未驗項 |
| --- | --- | --- | --- | --- |
| 隔離 | `configuration`、`_prepare_source`、雙庫標記與空庫守衛 | 沿用同庫、未確認、非空及標記錯置拒絕案例 | 本機 `python -m pytest tests/db/full_v1_recovery/test_restore_rehearsal.py -q -rs` 退出 0，21 通過、0 失敗、2 略過 | 本機缺 ENG02_ADMIN_DATABASE_URL，兩個資料庫案例由 hosted CI 執行 |
| 還原 | `_snapshot_tenant_db`、`step_verify_restore` | 保留各租戶筆數、ID、鍵及版本核對，來源程序結束才備份 | 同上，hosted 執行 `pytest tests/db -v` | 未使用正式資料 |
| 查核順序 | `run_rehearsal`、`step_restart_reconcile`、`_run_replay_checks` | 舊版同一程序內執行步驟 1–12，新版核對不同 PID、首筆 READ、兩輪重播無 WRITE 及兩項 PENDING | 同上，完整演練測試核對四類操作與來源不變 | 僅模擬供應商 |
| 耗時與計數 | `StepRecorder.run` 與失敗反例 | 舊版首步拋例外的 probe 得 0 通過、1 失敗、0 略過。新版首步失敗應有 11 略過，第二步失敗應有 10 略過 | 本機上述專項及 `python3 scripts/validate_repository.py`、`python3 scripts/check_secret_hygiene.py` 均退出 0 | 不能推估正式復原時間 |

## #73 原始驗收紀錄（保留當時驗證狀態）

對照 [AI_COLLABORATION_GUIDE.md §0.7](../../AI_COLLABORATION_GUIDE.md) 與 [tests/db/full_v1_recovery/test_restore_rehearsal.py](../../tests/db/full_v1_recovery/test_restore_rehearsal.py)：

| 驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 本機實跑命令、退出碼與證據位置 | 未驗項與具體限制 |
|---|---|---|---|---|
| 1. 僅允許隔離且可辨識的合成演練來源與全新還原目標，拒絕相同或未確認隔離設定 | `scripts/full_v1_recovery.py`（`configuration`、`offline`、`find_pg_tool`、`_check_empty_and_marker`、`_verify_app_role_posture`、`_sanitize_stderr`）；`tests/db/full_v1_recovery/test_restore_rehearsal.py`（`test_configuration_rejects_unsafe_or_unconfirmed_settings`、`test_cli_rejects_extra_args_and_unsafe_env`、`test_offline_audit_hook_blocks_network`、`test_provider_call_recorder_and_missing_pg_tool`、`test_isolation_guards_reject_unmarked_swapped_and_nonempty_databases`） | 本卡新增演練腳本，無舊版可重現 → 離線實跑確認 17 組危險設定拒絕、CLI 拒絕多餘參數與 4 組不安全環境、3 種網路 audit hook 封鎖與缺工具拒絕（`StartupError`），stderr 清理亦遮罩密碼 | `/tmp/fv1dev2-env/bin/python -m pytest tests/db/full_v1_recovery/test_restore_rehearsal.py -v`（exit 0，20 passed, 2 skipped）；`python3 -m py_compile scripts/full_v1_recovery.py tests/db/full_v1_recovery/test_restore_rehearsal.py`（exit 0）；`python3 scripts/eng09_preflight.py --env-file .env.example --example`（exit 0）；`python3 scripts/check_secret_hygiene.py`（exit 0）；`python3 scripts/validate_repository.py`（exit 0） | 本 VM 無 PostgreSQL 16 伺服端與 `pg_dump`/`pg_restore` 用戶端（未設 `ENG02_ADMIN_DATABASE_URL`，且受 VM 限制不得啟動 Docker Compose），`test_isolation_guards_reject_unmarked_swapped_and_nonempty_databases` 略過（skip），須由同版 hosted CI `db-repository-tests` 實跑確認，不可由本機離線測試代替 |
| 2. 使用正式遷移與合成資料實際備份還原，核對各租戶筆數及原 business operation key | `scripts/full_v1_recovery.py`（`step_migrate_source`、`step_seed_synthetic`、`step_snapshot_source`、`step_pg_dump`、`step_pg_restore`、`step_verify_restore`、`step_verify_ops_queries`、`run_rehearsal` 動態還原狀態讀取）；`tests/db/full_v1_recovery/test_restore_rehearsal.py`（`test_full_backup_restore_and_restart_reconciliation_rehearsal`） | 本卡新增演練腳本，無舊版可重現 → 沿用 `db/migrate.py`（0001–0014）、`app_role` RLS、`#32` `ops_repository.affected_operations` 與 `operational_alerts` 雙租戶覆核，所有還原狀態由 `target_snapshot` 動態讀回 | 同上 `py_compile`、`validate_repository.py`、`check_secret_hygiene.py`、`eng09_preflight.py`（exit 0）；`/tmp/fv1dev2-env/bin/python -m pytest tests --ignore=tests/db -q`（exit 0，651 passed）；`node tests/prototype-regression.cjs`（exit 0，18/18）；`node tests/workbench_frontend_test.cjs`（exit 0，11/11） | 本 VM 無 PostgreSQL 16 與 `pg_dump`/`pg_restore`（未設 `ENG02_ADMIN_DATABASE_URL`），`test_full_backup_restore_and_restart_reconciliation_rehearsal` 略過（skip）；實際備份還原、遷移與跨租戶筆數／業務鍵比對須由同版 hosted `db-repository-tests` CI 實跑確認 |
| 3. 程序重啟後對 UNKNOWN 先查核，驗證訂位／退款／發布／通知無重複副作用且外部審核維持獨立狀態 | `scripts/full_v1_recovery.py`（`step_restart_reconcile`、`_reconcile_refund_in_tx`、`_reconcile_notification_in_tx`、`_run_replay_checks`、`step_verify_invariants`、`ProviderCallRecorder.count`）；`tests/db/full_v1_recovery/test_restore_rehearsal.py`（`test_provider_call_recorder_and_missing_pg_tool`、`test_full_backup_restore_and_restart_reconciliation_rehearsal`） | 本卡新增演練腳本，無舊版可重現 → 移出多餘外層呼叫交易改由 `FulfillmentService` 短交易自行承接、由資料庫動態讀回 `refund_state` 與各終態、驗證重啟首筆外部呼叫必為 `READ`、兩次重播零 `WRITE`、`PENDING` 退款與發布維持獨立且來源庫未受改動 | `/tmp/fv1dev2-env/bin/python -m pytest tests/db/full_v1_recovery/test_restore_rehearsal.py -v`（exit 0，20 passed, 2 skipped，`ProviderCallRecorder.count` 離線實測通過）；其餘非 DB 套件與靜態檢查同上（exit 0） | 本 VM 無 PostgreSQL 16（`test_full_backup_restore_and_restart_reconciliation_rehearsal` 略過），實際重啟後資料庫狀態收斂、防重送反例與跨租戶 RLS 覆核待同版 hosted `db-repository-tests` CI 實跑；真實供應商 API／金流／OTA／簡訊閘道未執行（僅合成模擬邊界） |
| 4. 記錄實際步驟與耗時及成功／失敗／略過數，清楚區分資料庫實測與供應商模擬 | `scripts/full_v1_recovery.py`（`StepRecorder`、`evidence_boundary`、`summary`、`steps`、`operations` 動態統計）；`docs/operations/full-v1-recovery.md` | 本卡新增演練腳本與文件，無舊版可重現 → JSON 報告固定輸出 12 步耗時、計數、`evidence_boundary`（`database_real`／`provider_mock`／`not_executed`）與由實際呼叫紀錄及快照組裝的 `operations` 結果 | `python3 scripts/validate_repository.py`（exit 0）；`python3 scripts/check_secret_hygiene.py`（exit 0） | 同版實跑耗時數值與 `summary` 實測 JSON 輸出待同版 hosted `db-repository-tests` CI 產出 |

## 原卡接回位置

- 本卡 `FV1-RECOVERY-DEV-2` 僅交付隔離資料庫備份還原與重啟查核順序演練（對應 `V1-AT-028`、`V1-AT-045`、`V1-AT-055`、`V1-AT-057` 的資料庫與模擬邊界基礎）。
- 合併後由原卡 `FV1-RECOVERY`（待 `FV1-EXECUTION`、`FV1-DELIVERY`、`FV1-AFTERCARE`、`FV1-PUBLISH` 完成後）從 [scripts/full_v1_recovery.py](../../scripts/full_v1_recovery.py) 與 [docs/operations/full-v1-dev.md](./full-v1-dev.md) 接回完整產品流程、真實供應商測試環境查核與效能／維運演練驗收。

---

## FV1-RECOVERY-DEV-5：隔離 PostgreSQL 通知回執來源與重啟零重送還原測試

本節對應開發子卡 `FV1-RECOVERY-DEV-5`（基線 `2519d4e7fcbbd255ce839b14c6a5273a75344c65`，包含 `#154` `d725b00` 與 `#148` `7cdac3d`），在不改動原卡 `FV1-RECOVERY`、既有四領域演練腳本 [scripts/full_v1_recovery.py](../../scripts/full_v1_recovery.py) 或既有 `send_notification` 契約的前提下，新增獨立的通知回執來源與重啟零重送隔離還原測試 [tests/db/full_v1_recovery/test_notification_receipt_restore.py](../../tests/db/full_v1_recovery/test_notification_receipt_restore.py)，並將可共用之隔離庫與標記初始化抽至 [tests/db/full_v1_recovery/test_restore_rehearsal.py](../../tests/db/full_v1_recovery/test_restore_rehearsal.py)（`isolated_recovery_sandbox`、`mark_db`、`mark_recovery_pair`）。

> [!IMPORTANT]
> 新測試已移除「以 mock `lookup_delivery` 成功直接推定通知送達」的做法：還原後僅透過正式 [services/delivery/receipt_replay.py](../../services/delivery/receipt_replay.py) 的 `replay_notification` 依 `outbox_event`（`RESULT`／`DISPATCH`）、`execution_attempt`、`execution_task` 與 `inbox_event` 重建狀態；不複製投影器，且不取代原卡 `FV1-RECOVERY` 的完整產品接續與真實外部環境驗收。

### 隔離機制、控制變因對照與執行指標

1. **隔離環境與網路封鎖**：
   - 沿用 `FV1_RECOVERY_ISOLATED_CONFIRMED=yes`、`FV1_PROVIDER_MODE=offline`、隨機命名的可拋棄空庫（`fv1_rec_src_*`／`fv1_rec_dst_*`）、資料庫 `COMMENT ON DATABASE` 標記（`SOURCE_MARKER`／`TARGET_MARKER`）、非管理員 `app_role` 與雙子程序 `sys.addaudithook(offline)`（在 `seed_source` 與 `verify_target` 子程序內皆驗證 `socket.getaddrinfo`、`socket.connect`、`socket.sendto` 會觸發 `StartupError`）。
   - 來源子程序以 [db/migrate.py](../../db/migrate.py) 執行 `0001`–`0014` 遷移後，依 `0014_full_v1.up.sql` 正式欄位（未安裝 `services/organization/install.sql`，故不含額外欄位 `store_role`）建立 `operating_organization`、`tenant.organization_id` 與對應 `REHEARSAL_ACTOR` 及 `source_app["user"]` 之 `store_membership`，並於還原前後以 `app_role` + RLS 核對 10 張表（含 `store_membership`）與單租戶可見性後退出；由主程序執行 `pg_dump --format=custom --no-owner` 與 `pg_restore --exit-on-error --single-transaction --no-owner` 至目標空庫，再啟動獨立 `verify_target` 子程序連線目標庫驗證還原快照並執行首次查核與兩次跨連線重播（`replay_1`、`replay_2`）。
2. **十組控制變因對照（`tenant_a`）與雙租戶隔離（`tenant_b`）**：
   - 正式任務以 `request_snapshot` 含 `notification_id`、`kind='ACTION'`、`operation='notification.send'`、`business_key=f"notification.send:{notification_id}"` 與同雜湊的 `DISPATCH` 嘗試建立，並透過 [services/delivery/notification_events.py](../../services/delivery/notification_events.py)（`append_notification_result`、`append_notification_dispatch`）寫入正式 outbox；僅於模擬歷史異常派送（`mismatched_attempt_hash`、`non_action_task_kind`）改以 `outbox_inbox_repository.append_outbox_event` 還原舊資料，以對應 `#154` 守衛。
   - | 情境名稱 | 單一控制變因 | 還原後 `replay_notification` 預期結果 | 任務狀態與完成證據 |
   |---|---|---|---|
   | `delivered_match` | 基準組：同租戶、同嘗試、來源三欄完全吻合、`DELIVERED` | `status=DELIVERED`、`requirement_met=True`、`applied_receipts=(receipt_id,)`、`resend=NONE` | 首次轉 `DONE` 並寫入 1 筆 `NOTIFICATION_DELIVERY_CONFIRMATION`；重播兩次不重寫 |
   | `wrong_source_account` | 僅變更 `inbox_event.connector_account_id` 為 `ACCOUNT_B` | `status=UNKNOWN`、`requirement_met=False`、`unlinked=(receipt_id,)` | 維持 `UNKNOWN`、0 筆完成證據 |
   | `wrong_source_environment` | 僅變更 `inbox_event.environment` 為 `SANDBOX` | `status=UNKNOWN`、`requirement_met=False`、`unlinked=(receipt_id,)` | 維持 `UNKNOWN`、0 筆完成證據 |
   | `wrong_source_producer` | 僅變更 `inbox_event.producer` 為 `sms-gateway-b` | `status=UNKNOWN`、`requirement_met=False`、`unlinked=(receipt_id,)` | 維持 `UNKNOWN`、0 筆完成證據 |
   | `wrong_attempt` | 僅變更 `raw_payload.attempt_id` 為另一 UUID | `status=UNKNOWN`、`requirement_met=False`、`unlinked=(receipt_id,)` | 維持 `UNKNOWN`、0 筆完成證據 |
   | `accepted_only` | 僅變更 `raw_payload.receipt_kind` 為 `ACCEPTED` | `status=ACCEPTED`、`requirement_met=False`、`resend=WAIT` | 維持 `UNKNOWN`、0 筆完成證據 |
   | `cross_tenant_receipt` | 同 `notification_id`/`attempt_id` 送達回執寫入 `tenant_b`，及 `tenant_a` 自報 `tenant_id=tenant_b` | `tenant_a` 不見 `tenant_b` 回執、自報列進 `unlinked`；`tenant_b` 重播拋 `missing original result` | 維持 `UNKNOWN`、0 筆完成證據 |
   | `missing_dispatch_outbox` | 僅省略 `DISPATCH` outbox（保留任務與 `DISPATCH` 嘗試） | 拋 `ValueError("lacks dispatch outbox")` | 維持 `UNKNOWN`、0 筆完成證據 |
   | `mismatched_attempt_hash` | 僅將 `execution_attempt.request_hash` 改為不相符雜湊（`#154`） | 拋 `ValueError("persisted notification attempt")` | 維持 `UNKNOWN`、0 筆完成證據 |
   | `non_action_task_kind` | 僅將 `execution_task.kind` 改為 `GROUP`（`#154`） | 拋 `ValueError("persisted notification attempt")` | 維持 `UNKNOWN`、0 筆完成證據 |
   - `tenant_b` 另設控制組通知任務，確認還原與 `tenant_a` 兩次重播後 `tenant_b` 全表筆數與識別完全不變；來源庫亦全程保持全部任務為 `UNKNOWN` 與 0 筆完成證據。
3. **記錄欄位與限制**：
   - 測試執行結束後於去識別化 JSON 輸出記錄 `processes`（`seed`/`verify` PID）、`dump`（`bytes`/`sha256`/`elapsed_ms`）、`restore`（`elapsed_ms`）、`seed_elapsed_ms`、`verify_elapsed_ms`（含 `restart_first_check`、`replay_1`、`replay_2` 分段耗時）、`pre_backup_db_dispatches`（從來源快照核計的 `DISPATCH` 嘗試與通知 `DISPATCH` outbox 筆數：`tenant_a` `10/9`、`tenant_b` `1/1`、合計 `11/10`）、`pre_backup_synthetic_sends`（`0`，備份前僅寫入資料庫嘗試與事件，不觸發合成通知通道送出，亦不稱為外部寫入）、`post_replay_db_dispatches`（重播後核計結果，須與備份前一致）、`write_counts`（透過 `_SyntheticNotificationSendGuard` 與 `ProviderCallRecorder` 在 `SyntheticNotificationMock` 邊界攔截並核計：`restart_first_check_synthetic_sends=0`、`replay_1_synthetic_sends=0`、`replay_2_synthetic_sends=0`、`post_restore_synthetic_sends=0`、`post_restore_synthetic_lookups=0`、`counterexample_blocked_synthetic_sends=1`、`replay_1_db_deltas=0`、`replay_2_db_deltas=0`）、各階段 10 張表（含 `tenant` 與 `store_membership`）筆數快照與 10 組情境結果。
   - **限制**：`pg_dump`/`pg_restore` 實跑、跨程序 PG 交易與 `replay_notification` 還原驗證須於具 PostgreSQL 16 與 `ENG02_ADMIN_DATABASE_URL` 的 hosted CI `db-repository-tests` 執行；本機沙盒無 PostgreSQL 伺服端、無 `pg_dump`/`pg_restore` 用戶端且受限不得啟動 Docker Compose，本機僅實跑離線單元與既有非 DB 回歸，不以離線檢查代替資料庫與外部渠道驗收。

### 驗收與證據對照表（AI Collaboration Guide §0.7）

> [!NOTE]
> - PR [#169](https://github.com/ajoe734/travel-ai-platform/pull/169) 由 Codex 依 `FV1-RECOVERY-DEV-5-UNBLOCK-MANUAL-UNBLOCK` 僅代為普通推送原 SHA `30e36223b69d594a49202d2762dc6e3a5e30d05b` 並建立 PR，未更動候選提交，Codex 仍具獨立審查資格。
> - 舊候選 `30e36223b69d594a49202d2762dc6e3a5e30d05b` 於 hosted CI（PR run `50168535510` / job `154710093995`：505 passed, 1 failed；push run `50168525652` / job `154710058490`：468 passed, 1 failed；`validate` 與 `db-migration-lifecycle` 皆通過）失敗於 `test_isolated_pg_restore_notification_receipt_source_and_zero_resend` 的 `seed_source` 階段：`_seed_source_worker` 只建立無 `organization_id` 的租戶，未建立 `operating_organization` 與對應 `REHEARSAL_ACTOR`/`source_app["user"]` 之 `store_membership`，導致 `case_repository.create_case` 遭 `0014_full_v1.up.sql` 的 `fv1_store_guard` 拒絕，該次尚未進入 `pg_dump`、`pg_restore` 或 `replay_notification` 驗證。
> - 本次接續核對：從 `antigravity2/fv1-recovery-dev-5` 的 `d1df257d1aa2777e6385db5950ed3e690ed71a5c`（祖先為 `30e36223b69d594a49202d2762dc6e3a5e30d05b`）接回；已比對仍開啟的 [#73](https://github.com/ajoe734/travel-ai-platform/pull/73)（`d7ed48e35b2c246ce29b431cdcc6bae5aa3f5fb9`）與 `dev` 既有演練（`#76` `4a3d893`、`#88` `d43d912`、`#136` `7edfa09`、`#148` `7cdac3d`），未重套或覆寫；正常 `git merge --no-ff origin/dev`（`e525edeb393da7d76b334586b340cbfa4fd2e0ac`，含 `#154`、`#167`、`#173`、`#183`、`#214`、`#219`）產生 `67beaf8594f885a3488fa15112f35b312db7e107` 並普通快轉更新 PR #169。本文件補記該實跑證據後提交的新 SHA 仍須對應同一 SHA hosted CI 綠燈交 Codex 獨審。
> - **驗收 4 退修紀錄（`dd89faa90f47827767d4f2615abc99c77446d704`）**：Codex 獨審 `dd89faa90f47827767d4f2615abc99c77446d704`（雖 PR run [`50575337820`](https://github.com/ajoe734/travel-ai-platform/actions/runs/50575337820) / job [`156056345255`](https://github.com/ajoe734/travel-ai-platform/actions/runs/50575337820/job/156056345255) 750 passed 與 push run [`50575335170`](https://github.com/ajoe734/travel-ai-platform/actions/runs/50575335170) 皆成功）退修驗收 4：`_verify_target_worker` 將唯一累加 `external_calls` 的 `_forbid_external_call` 傳入 `_reconcile_restored_notification`，但後者立即 `del forbidden_external_call`（`dis.get_instructions` 僅 `DELETE_FAST`），導致 `post_restore_external_writes` 永遠為 `0`；且安裝 `sys.addaudithook(offline)` 後呼叫 `SyntheticNotificationMock.send` 仍會在 `ProviderCallRecorder` 記下 1 筆 `WRITE`，無須 socket 或 DB 變化；另原 `pre_backup_writes = len(cases) + 1` 未觀測通道寫入卻標示為寫入。
> - **修復與實測接續（`5e39c4d567e2e6ece3e9dcf2fdbaa8832dbb79d2`）**：移除死參數 `forbidden_external_call`，新增 `_SyntheticNotificationSendGuard`（封裝 `ProviderCallRecorder` 與 `SyntheticNotificationMock.send`/`lookup_delivery` 攔截與還原）、`_db_dispatch_counts` 與 `_snapshot_table_deltas`，並於 `_seed_source_worker` 與 `_verify_target_worker` 涵蓋 `pre_backup_seed`、`restart_first_check`、`replay_1`、`replay_2` 與一次刻意合成送出反例（`counterexample_send`）；另增 2 項離線回歸測試。本文件補記該實跑證據後提交的新 SHA 仍須對應同一 SHA hosted CI 綠燈交 Codex 獨審。

#### 驗收 4 修復後之隔離 PostgreSQL 16 實測指標（`5e39c4d567e2e6ece3e9dcf2fdbaa8832dbb79d2`）

- Hosted CI：PR run [`50576217370`](https://github.com/ajoe734/travel-ai-platform/actions/runs/50576217370)（`validate` 36s、`db-migration-lifecycle` 26s、`db-repository-tests` job [`156059084381`](https://github.com/ajoe734/travel-ai-platform/actions/runs/50576217370/job/156059084381) 全數 `success`；`pytest tests/db -v`：`752 passed, 9 warnings in 70.66s`）與 push run [`50576214744`](https://github.com/ajoe734/travel-ai-platform/actions/runs/50576214744)（`validate` 35s、`db-migration-lifecycle` 30s、`db-repository-tests` job [`156059076251`](https://github.com/ajoe734/travel-ai-platform/actions/runs/50576214744/job/156059076251) 全數 `success`；`752 passed, 9 warnings in 84.58s`）。
- 隔離通知回執還原（PR job `156059084381` 實測 JSON）：
  - 雙子程序 PID：`seed=4735`、`verify=4747`（跨程序重新連線）。
  - 備份與還原：`dump.bytes=338512`、`dump.sha256=29deab8efc9c091396bd63350314196e26c613b43285be997bcf383673040fc2`、`dump.elapsed_ms=314.01`、`restore.elapsed_ms=275.835`。
  - 階段耗時（ms）：`seed_elapsed_ms=347.682`、`verify_elapsed_ms.total=245.042`（`restart_first_check=56.381`、`replay_1=83.892`、`replay_2=53.923`）。
  - 資料庫派送核計（非外部寫入）：`pre_backup_db_dispatches` 與 `post_replay_db_dispatches` 皆為 `tenant_a={"dispatch_attempts": 10, "dispatch_outbox_events": 9}`、`tenant_b={"dispatch_attempts": 1, "dispatch_outbox_events": 1}`、`total_dispatch_attempts=11`、`total_dispatch_outbox_events=10`。
  - 可觀測合成通道守衛計數：`pre_backup_synthetic_sends=0`、`write_counts={"restart_first_check_synthetic_sends": 0, "replay_1_synthetic_sends": 0, "replay_2_synthetic_sends": 0, "post_restore_synthetic_sends": 0, "post_restore_synthetic_lookups": 0, "counterexample_blocked_synthetic_sends": 1, "replay_1_db_deltas": 0, "replay_2_db_deltas": 0}`。
  - 10 張追蹤表筆數（`restored` → `after_first_check` → `after_replay_1` → `after_replay_2`）：
    - `tenant_a`：`tenant=1`、`store_membership=1`、`case_record=1`、`work=1`、`execution_task=10`、`execution_attempt=10`、`execution_attempt_observation=10`、`outbox_event=21`、`inbox_event=10`、`completion_evidence=0 → 1 → 1 → 1`。
    - `tenant_b`（對照與隔離）：`tenant=1`、`store_membership=1`、`case_record=1`、`work=1`、`execution_task=1`、`execution_attempt=1`、`execution_attempt_observation=1`、`outbox_event=4`、`inbox_event=1`、`completion_evidence=0 → 0 → 0 → 0`。
  - 10 組情境實測結果（`first_outcome / first_status / task_status / replay_1 / replay_2`）：
    - `delivered_match`：`delivered / DELIVERED / DONE / already_done / already_done`
    - `wrong_source_account`、`wrong_source_environment`、`wrong_source_producer`、`wrong_attempt`、`cross_tenant_receipt`：`held / UNKNOWN / UNKNOWN / held / held`
    - `accepted_only`：`held / ACCEPTED / UNKNOWN / held / held`
    - `missing_dispatch_outbox`、`mismatched_attempt_hash`、`non_action_task_kind`：`rejected / null / UNKNOWN / rejected / rejected`
- 原四領域復原回歸（同 PR job `156059084381`）：`tests/db/full_v1_recovery/` 45/45 實跑通過（`test_affected_operations.py` 3、`test_notification_receipt_restore.py` 6、`test_restore_alert_identity.py` 13、`test_restore_rehearsal.py` 23）；其中 `test_full_backup_restore_and_restart_reconciliation_rehearsal` 跨程序 `source=4829`、`reconciliation=4827`，12/12 步驟通過（`total_elapsed_ms=1193.518`、`failed=0`、`skipped=0`）。

#### 同步 dev 後之隔離 PostgreSQL 16 實測指標（`67beaf8594f885a3488fa15112f35b312db7e107`，歷史紀錄）

- Hosted CI：PR run [`50575037878`](https://github.com/ajoe734/travel-ai-platform/actions/runs/50575037878)（`validate`、`db-migration-lifecycle`、`db-repository-tests` job [`156055403605`](https://github.com/ajoe734/travel-ai-platform/actions/runs/50575037878/job/156055403605) 全數 `success`；`pytest tests/db -v`：`750 passed, 9 warnings in 68.15s`）與 push run [`50575037658`](https://github.com/ajoe734/travel-ai-platform/actions/runs/50575037658)（job [`156055404114`](https://github.com/ajoe734/travel-ai-platform/actions/runs/50575037658/job/156055404114) 全數 `success`；`750 passed, 9 warnings in 93.89s`）。
- 隔離通知回執還原（PR job `156055403605` 實測 JSON）：
  - 雙子程序 PID：`seed=4705`、`verify=4739`（跨程序重新連線）。
  - 備份與還原：`dump.bytes=338517`、`dump.sha256=2868795f4ca72b3c330663025ddba0b2c47197a7f17f638c524f830b340460f9`、`dump.elapsed_ms=425.376`、`restore.elapsed_ms=265.261`。
  - 階段耗時（ms）：`seed_elapsed_ms=352.863`、`verify_elapsed_ms.total=233.688`（`restart_first_check=55.784`、`replay_1=95.451`、`replay_2=53.022`）。
  - 寫入計數：`pre_backup_writes=11`、`write_counts={"post_restore_external_writes": 0, "replay_1_db_deltas": 0, "replay_2_db_deltas": 0}`。
  - 10 張追蹤表筆數（`restored` → `after_first_check` → `after_replay_1` → `after_replay_2`）：
    - `tenant_a`：`tenant=1`、`store_membership=1`、`case_record=1`、`work=1`、`execution_task=10`、`execution_attempt=10`、`execution_attempt_observation=10`、`outbox_event=21`、`inbox_event=10`、`completion_evidence=0 → 1 → 1 → 1`。
    - `tenant_b`（對照與隔離）：`tenant=1`、`store_membership=1`、`case_record=1`、`work=1`、`execution_task=1`、`execution_attempt=1`、`execution_attempt_observation=1`、`outbox_event=4`、`inbox_event=1`、`completion_evidence=0 → 0 → 0 → 0`。
  - 10 組情境實測結果（`first_outcome / first_status / task_status / replay_1 / replay_2`）：
    - `delivered_match`：`delivered / DELIVERED / DONE / already_done / already_done`
    - `wrong_source_account`、`wrong_source_environment`、`wrong_source_producer`、`wrong_attempt`、`cross_tenant_receipt`：`held / UNKNOWN / UNKNOWN / held / held`
    - `accepted_only`：`held / ACCEPTED / UNKNOWN / held / held`
    - `missing_dispatch_outbox`、`mismatched_attempt_hash`、`non_action_task_kind`：`rejected / null / UNKNOWN / rejected / rejected`
- 原四領域復原回歸（同 PR job `156055403605`）：`tests/db/full_v1_recovery/` 43/43 實跑通過（`test_affected_operations.py` 3、`test_notification_receipt_restore.py` 4、`test_restore_alert_identity.py` 13、`test_restore_rehearsal.py` 23）；其中 `test_full_backup_restore_and_restart_reconciliation_rehearsal` 跨程序 `source=4799`、`reconciliation=4797`，12/12 步驟通過（`total_elapsed_ms=1175.825`、`failed=0`、`skipped=0`）。

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
|---|---|---|---|---|
| 1. 使用隔離合成來源庫與目標庫實跑 `pg_dump` 及 `pg_restore` 並核對還原筆數與操作識別 | `tests/db/full_v1_recovery/test_restore_rehearsal.py`（`isolated_recovery_sandbox`、`mark_db`、`mark_recovery_pair`）；`tests/db/full_v1_recovery/test_notification_receipt_restore.py`（`REHEARSAL_ACTOR`、`TRACKED_TABLES`、`_seed_source_worker`、`_verify_target_worker`、`_snapshot_notification_state`、`test_isolated_pg_restore_notification_receipt_source_and_zero_resend`） | 舊版 `30e36223` 於 hosted `db-repository-tests`（PR run `50168535510` / push run `50168525652`）在 `seed_source` 因缺 `operating_organization`、`tenant.organization_id` 與 `store_membership` 遭 `fv1_store_guard` 拒絕（尚未進入備份還原） → 修正版並同步 `origin/dev`（`67beaf85`）補齊僅含 `0014` 正式欄位之組織與成員資格初始化（保留 `app_role` 與 RLS）、核對 10 張表筆數與單租戶 RLS 可見性，實跑 `pg_dump`（338517 bytes, 425.376 ms）與 `pg_restore`（265.261 ms）且雙子程序 PID 不同（`4705` vs `4739`） | Hosted CI（`67beaf85`）：PR run `50575037878` / job `156055403605` 與 push run `50575037658` / job `156055404114` 皆 `success`（`750 passed, 9 warnings`）；本機 `/tmp/fv1dev2-env/bin/python -m pytest tests/db/full_v1_recovery/ -v -rs`（exit 0，37 passed, 6 skipped） | 本 VM 無 PostgreSQL 16 與 `pg_dump`/`pg_restore`（未設 `ENG02_ADMIN_DATABASE_URL`），本機略過 6 項 PG 測試，實際備份還原由 hosted CI 執行；未使用正式資料 |
| 2. 正式 `replay_notification` 在還原及重新連線後只認列同租戶同嘗試且來源吻合的送達回執 | `services/delivery/receipt_replay.py`（`replay_notification`、`_verify_dispatch_attempts`）；`tests/db/full_v1_recovery/test_notification_receipt_restore.py`（`_seed_case`、`_reconcile_restored_notification`、`_assert_scenario_outcomes`） | 舊版 `30e36223` 在 `seed_source` 中止，未進入還原後 `replay_notification` → `67beaf85` 實跑還原與重連後，移除 mock `lookup_delivery` 推定送達，僅經 `replay_notification` 核對同租戶、同嘗試且三欄來源吻合之 `delivered_match` 轉為 `DELIVERED`／`DONE` 並寫入 1 筆 `NOTIFICATION_DELIVERY_CONFIRMATION` | Hosted CI PR job `156055403605` `test_isolated_pg_restore_notification_receipt_source_and_zero_resend` `PASSED`；本機離線 `test_delivery_evidence_candidate_requires_verified_delivered_state`、`test_worker_rejects_unsafe_env_and_enforces_offline_hook` `PASSED`（exit 0） | 僅合成隔離庫與 `app_role` RLS 驗證，不含真實渠道 API 或正式通知服務接線 |
| 3. 缺少派送關聯或來源不符及只有 `ACCEPTED` 時不得認列送達或生成送達完成證據 | `tests/db/full_v1_recovery/test_notification_receipt_restore.py`（`wrong_source_account`、`wrong_source_environment`、`wrong_source_producer`、`wrong_attempt`、`accepted_only`、`cross_tenant_receipt`、`missing_dispatch_outbox`、`mismatched_attempt_hash`、`non_action_task_kind`；`_delivery_evidence_candidate`） | 舊版未進入還原驗證 → `67beaf85` 實庫整合驗證 9 組反例全數符合預期：4 組來源/嘗試錯配與 `cross_tenant_receipt` 維持 `held/UNKNOWN`、`accepted_only` 維持 `held/ACCEPTED` 任務 `UNKNOWN`、3 組缺派送/`#154` 異常維持 `rejected/UNKNOWN`，完成證據合計維持 1 筆（僅來自 `delivered_match`） | Hosted CI PR job `156055403605` `PASSED`（含 `completion_evidence`：`tenant_a` `0 → 1 → 1 → 1`、`tenant_b` `0`）；本機離線 `test_delivery_evidence_candidate_requires_verified_delivered_state` `PASSED`（exit 0） | 未測真實 webhook 驗簽與外部渠道回執格式 |
| 4. 重播兩次不新增派送或外部寫入且保留原 business operation key | `tests/db/full_v1_recovery/test_notification_receipt_restore.py`（`_SyntheticNotificationSendGuard`、`SyntheticNotificationBlockedError`、`_db_dispatch_counts`、`_snapshot_table_deltas`、`_verify_target_worker` `restart_first_check`/`replay_1`/`replay_2`/`counterexample_send`、`claim_new_task_for_dispatch`/`acquire_lease`/`append_notification_dispatch` 防重送反例、`test_synthetic_notification_send_guard_detects_and_blocks_under_offline_hook`、`test_reconcile_guard_and_db_dispatch_count_helpers`、`test_second_dispatch_rejected_when_prior_attempt_not_failed`） | 舊版 `dd89faa9`：`del forbidden_external_call` 使 `post_restore_external_writes` 恆為 `0`，`offline` audit hook 下呼叫 `SyntheticNotificationMock.send` 仍會記 1 筆 `WRITE`，且 `pre_backup_writes=len(cases)+1` 未區分資料庫試行與外部寫入 → 修正版 `5e39c4d5` 移除死參數並將可觀測計數與阻擋接到 `SyntheticNotificationMock` 送出／查詢邊界；實庫驗證 `pre_backup_synthetic_sends=0`、`restart_first_check`/`replay_1`/`replay_2` 之 `synthetic_sends` 與 `lookups` 皆為 `0`、同一守衛成功攔截 1 次刻意合成送出反例（`counterexample_blocked_synthetic_sends=1` 且不改動 DB）、`replay_1_db_deltas=0`、`replay_2_db_deltas=0`、DB 派送核計前後一致（`11` 嘗試／`10` outbox）、`tenant_b` 全表不變、來源庫維持 `UNKNOWN` 且原 `(operation, business_key, request_hash, notification_id)` 與唯一 `DISPATCH` 嘗試完全保留 | Hosted CI（`5e39c4d5`）PR run `50576217370` / job `156059084381` 與 push run `50576214744` / job `156059076251` 皆 `success`（`replay_1=83.892 ms`、`replay_2=53.923 ms`）；本機離線 `pytest tests/db/full_v1_recovery/ -v -rs`（exit 0，39 passed, 6 skipped，含 `offline` hook 下未設守衛基線記 1 筆 `WRITE` → 守衛攔截 2 筆送出＋1 筆查詢→ 退出後還原） | 未涵蓋作業系統重開機、正式部署重啟或真實簡訊通道重送行為（僅於合成通知模擬邊界驗證） |
| 5. 保留原四領域復原回歸並分列實跑與略過及外部未驗項目 | `tests/db/full_v1_recovery/test_restore_rehearsal.py`、`tests/db/full_v1_recovery/test_restore_alert_identity.py`、`tests/db/full_v1_recovery/test_affected_operations.py`、`docs/operations/full-v1-recovery.md` | 抽離 `isolated_recovery_sandbox` 後未覆寫 `#73` 或 `dev` 演練腳本 → `5e39c4d5` 修復驗收 4 後，本機離線與 hosted PG 16 四領域回歸全數通過 | 本機實跑（exit 0）：`/tmp/aftercare2env/bin/python -m pytest tests/db/full_v1_recovery/ -v -rs`（39 passed, 6 skipped）、`pytest tests --ignore=tests/db -q`（2825 passed, 500 warnings）、`validate_repository.py`（797 links / 12 originals / 5 JS）、`check_secret_hygiene.py`、`eng09_preflight.py --env-file .env.example --example`、`node tests/prototype-regression.cjs`（18/18）、`node tests/workbench_frontend_test.cjs`（11/11）；hosted PR job `156059084381`：`tests/db/full_v1_recovery/` 45/45 passed（四領域 `12/12 steps`, `1193.518 ms`, `source=4829`, `reconciliation=4827`），全庫 `752 passed, 9 warnings` | 本機略過 6 項 PG 測試（`test_affected_operations.py` 3、`test_restore_rehearsal.py` 2、`test_notification_receipt_restore.py` 1），均已於 hosted CI 實跑通過；真實簡訊通道、供應商 API、正式部署與原母卡 `FV1-RECOVERY` 整體接續尚未執行 |

### FV1-RECOVERY-DEV-5 原卡接回位置

- 本卡僅交付通知回執來源核對與重啟零重送的隔離 PostgreSQL 還原驗證測試及營運驗證紀錄，未改動 [scripts/full_v1_recovery.py](../../scripts/full_v1_recovery.py) 的既有四領域演練或原卡 `FV1-RECOVERY` 狀態。
- 待原母卡 `FV1-RECOVERY` 整合 `FV1-DELIVERY` 正式通知派送接線（將 `notification_id`、`RESULT`/`DISPATCH` outbox 寫入與 `replay_notification` 查核接入產品服務流程）時，可從 [tests/db/full_v1_recovery/test_notification_receipt_restore.py](../../tests/db/full_v1_recovery/test_notification_receipt_restore.py) 的 `_reconcile_restored_notification` 與對照矩陣接回完整產品流程與真實渠道測試環境驗收。

## FV1-RECOVERY-DEV-8　正式通知未送達時的影響查詢

接回母卡 `FV1-RECOVERY` 的還原後唯讀查核步驟。在 DEV-6 的正式通知還原後、接收回執前，用已獲授權的據點登入與 actor 上下文執行下列查詢。先核對原任務鍵與狀態，收到正式送達回執後再查一次。既有 [演練腳本](../../scripts/full_v1_recovery.py) 的 `step_verify_ops_queries` 只以退款呼叫此函式，其舊版通知資料不適用本查詢。DEV-6、DEV-7 的還原流程維持原樣。

```python
conn.read_only = True
with db.tenant_transaction(conn, tenant_id):
    rows = ops_repository.affected_operations(
        conn, tenant_id=tenant_id, source_kind="notification",
        source_account=connector_account_id, environment=environment,
        operation="notification.send",
    )
```

- 帳號使用通知適配器的標準 UUID 字串。環境沿用正式通知契約，測試據點對應 `MOCK`。可省略 `operation`。不傳 `channel` 或 `source_revision`，訂單版次及回執識別均不能當作來源修訂。
- `QUEUED` 可尚無嘗試及觀察。`UNKNOWN` 保留原鍵先查核，不重送。`ACCEPTED` 仍待送達，最近觀察可為 `PENDING`。清單保留工作、任務、操作、原鍵、任務與通知狀態、最近觀察、期限和下次執行時間，不輸出收件路由、憑證、快照或事件內容。
- [affected_operations](../../db/repository/ops_repository.py) 依 [plan_order](../../services/delivery/orders.py) 與 [通知服務的 _load、notification_center](../../services/delivery/service.py) 核對正式契約、據點、工作與訂單、通知條件、操作鍵、快照及原始 RESULT。已派送者逐筆比對 DISPATCH 與嘗試。無法確認來源、已送達或終態任務均排除。空清單不能證明送達，仍須回查原通知與送達證據。

### 修復與驗證紀錄

基線為 `aa9d7cb70c253cf4e430bf11026248be3f8f6725`。以正式 migration 及 DEV-6 的 `_seed_formal_unknown` 建立合成訂單，渠道模擬逾時。重現命令為 `python -m pytest tests/db/full_v1_recovery/test_notification_affected_operations.py -q --tb=short`，使用隔離 PostgreSQL 16.2 與 `ENG02_ADMIN_DATABASE_URL`。下表案例均見[通知查詢回歸](../../tests/db/full_v1_recovery/test_notification_affected_operations.py)。

| 驗收情境 | 舊版結果與修正依據 | 修正後檢查 |
| --- | --- | --- |
| 無送達證據的 UNKNOWN | 基線套用首例，預設證據查詢為空，指定通知來源拋出「不支援的來源關聯」（退出 1） | `test_unknown_then_accepted_then_delivered` 查得唯一原任務，接受後仍列入，送達後排除 |
| 同鍵異租戶、帳號與通知錯配 | `ca7a9ed` 套用第二例，同時替換兩個帳號欄位並重算摘要時誤列（退出 1）。補核對派送事件來源與嘗試摘要 | `test_same_key_other_store_and_unproven_bindings` 排除錯配，復原原值後查得正確期限。第三例另驗同一工作兩個帳號各查得自己的通知 |
| 唯讀、最近觀察與輸出 | 沿用任務及最後嘗試投影，查詢不經會鎖列的服務入口 | PostgreSQL 唯讀交易重查，逐欄核對輸出、UNKNOWN 與 PENDING，模擬派送總數保持一次 |

程式與測試版本 `31788c48d6a6ace6a3f6835cfb61e95009d6a70e` 實跑 `python -m pytest tests/db/full_v1_recovery/ -q -rs --tb=short`，退出 0，50 通過、0 失敗、0 略過、9 項既有棄用警告。包含新增 3 例、原影響查詢 3 例及 DEV-6、DEV-7 備份還原。文件補記後執行 `python3 scripts/validate_repository.py` 與 `git diff --check`，均退出 0。最終候選 SHA、Codex2 獨審及同版 CI 由本卡交接與 PR 追蹤。未執行真實渠道派送、正式資料庫操作或母卡整體復原實測。

## FV1-RECOVERY 母卡接續流程

基線為 `dc960f8817a817c2a5da1198e57d000ce4f946ed`，包含 FV1-AFTERCARE。沿用 ENG-09、正式 migration 及上方隔離演練，不改原始附件。

### 事故處理

1. 在已選據點的 `StoreSession.command` 中，以管理者或營運人員呼叫 [incident_report](../../services/ops/recovery.py)。用 `source_kind` 指定 `approved_manifest`（工作授權與原批准逐項相符，使用據點環境 TEST／SANDBOX／PRODUCTION）、`refund`、`notification`、`channel_publication` 或 `completion_evidence`（使用各來源環境，模擬為 MOCK）。發布須帶渠道。優先看 `matched_source`、期限、租約、排程、最後觀察、退款及通知狀態。未匹配的積壓仍保留，不能據此推定未送出。另查 `operational_alerts` 的 inbox 例外及 outbox 筆數與最早時間。不要將原始追蹤、事件、業務鍵或路由寫入日誌。
2. 以 [operation_status](../../services/ops/recovery.py) 核對每項讀寫、轉接能力。帳號與環境取自連接器，能力取自 SDK 與最新資料庫觀察。相同時間的衝突證據、過期、撤權、停用及不相容均停止該操作。取得新證據後重新判斷。唯讀帳號保留查詢，寫入需回原系統處理並查證結果。即時通話、音訊訊息及轉接須各有自身證據。
3. 既有 ExecutionWorker 的發布路徑可使用下例。政策由部署端提供，例中數字僅為測試值。查核和派送分別限流。TX1 在同一租戶、帳號、環境與能力的交易鎖內計算滑動窗口，成功取得配額才一併提交 WorkEvent、嘗試與租約。拒絕會回滾，保留原任務。供應商指定的冷卻截止時間以帶時區的 `retry_after` 傳入，取其與配額釋放時間較晚者。排程器應於 `retry_at` 後重新判定。配額紀錄可跨程序保留，外部冷卻設定須由部署端保留。
4. 復原連線時，對已送出工作用原識別先查來源。待審維持等待，未知繼續查核。未送出項目重新驗證來源、批准與版本。訂位用原 FulfillmentService，售後用 Aftercare.reconcile，通知用 delivery.review 與經驗證回執，正式渠道排程用 publication.worker。禁止將這些任務交給僅實作發布的 ExecutionWorker。退款成功後仍列出待送達或失敗的結果通知。
5. 支援人員只可用已核准的一次性票呼叫 `inspect_connection`，結果限渠道及最後檢查時間。由既有 [支援授權](../../services/organization/support.py) 及資料庫函式核對登入、操作人、據點、目標、期限與撤回，按批准 ID 追蹤 AUTHORIZE、ENTER、INSPECT、EXIT。

```python
from datetime import timedelta
from services.ops.recovery import OperationPolicy, RecoveryWorker

scope = tenant_id, account_id, "TEST", "publication.update"
worker = RecoveryWorker(connection_factory, actor_id=actor_id, connector=connector, policies={
    (*scope, "DISPATCH"): OperationPolicy("publication.update", timedelta(hours=1), 1, timedelta(minutes=5)),
    (*scope, "RECONCILE"): OperationPolicy("publication.read", timedelta(hours=1), 10, timedelta(minutes=5)),
})
result = worker.dispatch_task(tenant_id, task_id, holder="ops", now=now)
```

### 母卡驗收與演練實測

程式與測試版本 `bf3e7891935a6edf84b05060e5a97e50c7f314cc`。[PostgreSQL 16 工作](https://github.com/ajoe734/travel-ai-platform/actions/runs/50609489024/job/156162358453) 執行 `pytest tests/db -v`，退出 0，977 通過、473 警告、無略過。[非 DB 工作](https://github.com/ajoe734/travel-ai-platform/actions/runs/50609489024/job/156162358673) 執行 `python3 -m pytest tests --ignore=tests/db -v`，退出 0，3111 通過、1358 警告。遷移、回滾與重建通過。後續只補本節，最終候選以 PR head 與同版 CI 為準。

| 驗收與觸發情境 | 原始碼及基線差異 | 實測結果與證據 | 限制 |
| --- | --- | --- | --- |
| 031、032、057、059 改版、限流、唯讀 | 基線 ExecutionWorker 檢查綁定，未套用本卡的逐操作窗口。RecoveryWorker 在 record_attempt 前核對最新能力 | [worker 測試](../../tests/db/full_v1_recovery/test_ops_worker.py) 版本不合保留 NEW，恢復後派送一次，重建 worker 後第二筆受限，停寫仍能查核一次。[健康測試](../../tests/full_v1/ops/test_health.py) 驗證期限及四類拒絕 | 新增入口，無舊版同名入口。配額由使用此入口的發布 worker 共同遵守。未變更其他服務的派送入口，未實測真實電話、轉接或渠道授權 |
| 044、積壓定位與支援 | 原有支援票及稽核保留。ops_repository 增加原批准清單關聯、售後與通知積壓，incident_report 不輸出快照、地址與原鍵 | 同一 worker 測試逐筆識別兩項發布、排除錯帳號與異租戶。錯店、重入被拒，合法票留下四項稽核。另見 [組織撤回測試](../../tests/db/full_v1_organization/test_lifecycle.py) | 只驗服務與資料庫，未操作瀏覽器 |
| 028、032、055 售後退款逾時 | 基線 affected_operations 只比對相同 operation。Aftercare._claim 產生 aftercare.refund，refund_repository 寫 refund。新增 _REFUND_BINDING 以正式補救關聯匹配 | [售後還原測試](../../tests/db/full_v1_recovery/test_aftercare_restore.py) 原鍵還原、查核兩次只呼叫一次 lookup，保留額 60 轉已退 60，待通知仍可見 | [96302cc](https://github.com/ajoe734/travel-ai-platform/actions/runs/50608762115/job/156160092820) 與 [b19589d](https://github.com/ajoe734/travel-ai-platform/actions/runs/50609024817/job/156160898472) 各 1 失敗，退出 1。兩輪均在建立 case 時被 fv1_store_guard 拒絕，未重現舊查詢。改用 setup_store 註冊 REHEARSAL_ACTOR 後通過。舊版差異僅據原碼核對 |
| 028、045、055 重啟、還原與重播 | 沿用 [演練入口](../../scripts/full_v1_recovery.py)，增加還原後積壓、來源與跨店核對 | [完整演練](../../tests/db/full_v1_recovery/test_restore_rehearsal.py) 及 [正式通知](../../tests/db/full_v1_recovery/test_delivery_service_restore.py)、[正式發布](../../tests/db/full_v1_recovery/test_publication_worker_restore.py) 同版通過 | 外部供應商與回執為合成，未執行正式交易、上線或生產 RPO／RTO 驗證 |

在既有 hosted 隔離 PostgreSQL 工作中可用 `pytest tests/db/full_v1_recovery -v -s` 重跑專項。使用一次性維護庫連線設定 `ENG02_ADMIN_DATABASE_URL`，由 fixture 建立隨機雙庫、標記與應用角色，遷移後製造逾時與待審資料。來源程序結束後以 pg_dump 備份、pg_restore 還原至空庫，先比對原操作鍵與租戶，再查合成來源，重播兩次並清除雙庫。以上指令僅供隔離環境。

- 四領域演練來源 PID 7423、查核 PID 7421，12 步皆通過，步驟耗時合計 1191.591 ms。備份 93.091 ms、還原 269.601 ms、首次查核 137.839 ms。追蹤表合計 A 店 46 筆、B 店 12 筆，還原逐表相同。查核後 A 店 59 筆，嘗試 4 → 8、觀察 4 → 8、證據 0 → 3、工作事件 4 → 6，B 店保持 12 筆。
- 訂位與通知由 UNKNOWN 到 DONE，退款到 SUCCEEDED，發布到 LIVE。另各一筆待審退款及發布維持 PENDING。六筆原操作各寫一次，重啟及重播新增外部寫入 0 次。
- 獨立正式服務演練的備份／還原耗時分別為售後 263.084／297.468 ms、通知 88.355／271.553 ms、發布 95.589／278.827 ms。售後合成收款方只見 submit、lookup；通知一次派送、一筆送達證據。各演練獨立計時，不能加總為服務停機時間。

## FV1-RECOVERY-CANARY-DEV-3　舊入口退役前覆核

接回原卡 `FV1-RECOVERY-CANARY` 的 UCV-12「回復與舊入口退役」。依原稿 `20d55580c830a55f6616b92825ba7850fe0ca8d8` 的 [UCV-12](https://github.com/ajoe734/travel-ai-platform/blob/20d55580c830a55f6616b92825ba7850fe0ca8d8/docs/collaboration/unified-conversation-implementation-tasks.md#L162-L166)，接續 #285 `579e4fff8c506419e16a47ce3a7d43690dfbe14d` 的日誌欄位與 #302 `61c0ff952063e26030b0a564e5817e04431f4393` 的發布停寫。**本版仍有直接 caller，沒有現場零流量證據，不可退役。** 跨渠道單一 owner 演練、現場取證、切換和刪除決定均留原卡。

### FV1-RETIRE-DUPLICATES　工作台與隔離入口退役覆核

2027-01-02 接續 `origin/dev@9ffb51b8`，依[現行路徑表](unified-conversation.md#5-舊入口退役盤點)覆核：

- 原 `services/application/journey.py::Journey` 與 `Application._journey` 已刪除；隔離店改由 `OfflineWorkspace`（`services/application/channels.py`）經 `create_application(..., mock_workspace=...)` 單一注入，續用相同的 `dev.journey.*` 收據與 `journey.*` 工作事件。重播查回前必先重核據點、`MOCK` 環境、員工權限與原案。
- `SameOriginWorkbenchWSGI` 已刪除，統一由 `create_same_origin_workbench_wsgi` 直接核對 `os.environ`、`127.0.0.1`、`offline` 與 `MOCK`；`PhoneAcceptanceHarness` 預設 `allow_synthetic_login=False`，未帶 `--drop-db` 的 `stop` 預設保留隔離庫。
- 工作台前端（`clients/full_v1/`）已刪除 `domains`／`domainFor` 假注入入口、無畫面的五組舊群組（`quote`、`package`、`conversation`、`voice`、`aftercare`）、`journeys:offline` 放寬條件、`resolved_key`、`consent` 與四個零呼叫動作（`work.verify`／`work.report`、`decision.clarify`／`decision.alternative`）。產品呼叫端僅保留客訴 `POST /v1/journeys/{id}/complain`；`tests/full_v1/integration/session.mjs` 已遷至 `GET /v1/workbench/works/{id}/status`，離線旅程測試改由 Python 直接呼叫 HTTP。
- 若需正式停用與下線任何對外契約，仍須保留原收據、inbox、outbox 與未決責任，逐租戶與渠道取得 `RUNTIME` 零流量／零在途與 `PENDING`／`UNKNOWN` 清零證據，並通過 `services/ops/retirement.py::assess_retirement_inventory` 與母卡 `canary_recovery` 覆核。

### 固定版本重查

以下為合入 #303 後的原碼盤點。從專案根目錄執行，換版時重查所有引用、注入點及測試替身，再對照部署清單、排程、外部 webhook 與在用客戶端。

```bash
rev=8d0fd91231a79ea11841ba444eb3e799fa535a1a
git show 20d55580c830a55f6616b92825ba7850fe0ca8d8:docs/collaboration/unified-conversation-implementation-tasks.md | sed -n '162,166p'
git grep -nE 'journeys|channels\.apply|inbound_event|run_worker_tick|dispatch_due_notifications|VoiceContinuationRequested' "$rev" -- clients services scripts
git grep -nE 'receive_(verified_text_inbound|inbound_message)|ingest_text_inbound|TextChannelAdapter|prepare_text_ai_reply_event|record_text_human_reply_event|apply_text_delivery_receipt|queue_customer_reply|VoiceService|VoiceGatewayBoundary|booking_confirmation|receive_asynchronous_media|verify_consent' "$rev" -- '*.py'
git show "$rev":services/voice/service.py | grep -n '    def '
```

| 入口 | 可重查的直接及間接 caller（行號屬於上述 rev） | 退役時須追蹤 |
| --- | --- | --- |
| 隔離旅程共用路徑 | `clients/full_v1/application.mjs:94–106,147–173` 的 read 選動作、command → request → POST `/v1/journeys/{work_id}/{action}` → `services/application/http.py:301–313` Application._dispatch → `journey.py:121–171` Journey.__call__ → `channels.py:26` apply。由同目錄 `__main__.py:136–144` create_dev_application 在有 store_label 時裝配（現行：`http.py:465–489` 將 `inquire`／`book` 改派 `booking.py:Booking.intake` → `journey.py:181` `intake`、`refund` 改派 `refunds.py:Refunds.preview`，其餘動作由 `journey.py:120–145` `Journey.__call__` → `channels.py:26` `apply` 承接，並由 `__main__.py:124–140` 經 `threads.py:600` `create_application` 統一組裝） | 限合成工作。先核對租戶、工作、商家權限及原 Idempotency-Key。重複請求可能在 Journey 回傳舊快照，入口計數也要包含這些請求 |
| text | `channels.py:29–51` 以 DIRECT、MOCK、offline.direct 建立 Message，直接呼叫 `services/conversations/inbound.py:86–147` receive_inbound_message → record_inbound_event → PersistentIdentityResolver.resolve → mark_inbox_processed | 未經下列 verified ingress。book 只共用 current_view，complain 走 Complaints.intake，GET trace 讀投影，均須與文字收件分計 |
| 驗證文字與附件 | `services/conversations/ingress.py:97–201` receive_verified_text_inbound → verifier.verify_inbound → `text.py:361–497` ingest_text_inbound → `connectors/messaging/text.py:665` TextChannelAdapter.map_inbound，回到 ingress 在租戶交易內呼叫 receive_inbound_message | 上層呼叫見 `tests/full_v1/delivery/test_verified_ingress.py:208,223`。未見應用或排程裝配。單獨 ingest 可呼叫 resolver.resolve，不能把記憶體投影當耐久 ACK |
| 文字回覆與回執 | 同目錄 `text.py:507,703,823` 的 prepare_text_ai_reply_event → outbound.prepare_reply、record_text_human_reply_event、apply_text_delivery_receipt → adapter.map_delivery_receipt。`durable.py:279–296` queue_customer_reply 亦呼叫 prepare_reply | 另查 `identity_resolution.py:102` IdentityResolver.receive 的記憶體去重。這些 API 在上述 HTTP／tick 未見接線，測試見 `tests/full_v1/conversations/test_text*py` |
| call | `channels.py:58–63` → `services/voice/service.py:48,82` VoiceService.create_session → start_session，持久化至 `db/repository/voice_repository.py` | 此處為 SIP_TEST，使用原案件與 offline: 加原鍵。服務另支援 WEBRTC，不得推定有實際電話接通 |
| end | `channels.py:65–69` 按租戶、案件、SIP_TEST 核對 session → VoiceService.disconnect_session → voice_repository.apply_session_command → `services/voice/continuation.py:25` continuation | 有案件操作時追加 VoiceContinuationRequested 至 outbox。斷線不表示操作已結束，保留回執及續接查核 |
| 語音服務其他呼叫 | `services/voice/service.py:63–260` media_events、set_recording_status、record_turn、verify_consent（直接 caller 為 `booking.py:10–18` booking_confirmation）、interrupt_for_correction、issue_resume_challenge、resume_session、close_session。更正與恢復亦走 continuation | 同檔 265–395 的 request_transfer、apply_transfer_result（追蹤 retain_followup、接手及 VoiceTransferConnected）、receive_asynchronous_media（含 AUDIO_MESSAGE）、set_media_status、create_playback、query_progress → apply_progress、set_playback_status、create_payment_link_handoff。上述其餘方法未見旅程或 tick 呼叫，合成 caller 見 `tests/db/full_v1_voice/` 與 `tests/db/full_v1_acceptance/test_call_refund.py` |
| 語音閘道 | `connectors/voice_gateway/boundary.py:498` VoiceGatewayBoundary 的 admit_session、connect_media、ingest_media_event、reconnect_session、disconnect_session、request_transfer、apply_transfer_result | 獨立 connector，未見此應用組裝到 VoiceService。同名方法不能合併計數，另查在途媒體、callback 和轉接結果 |
| 易混淆的收件 HTTP | `services/application/http.py:403–407` POST `/v1/conversations/inbound` → 無 store_label 時 `__main__.py:92–106,144` inbound_event → `services/workbench/service.py:503` → `repository.py:869` → `services/execution/engine.py:765` process_inbound_event（現行：`http.py:585–589` → `__main__.py:94–110,139` 經 `threads.py:600` `create_application` 注入 `inbound_event` → `services/workbench/service.py:521` → `repository.py:889` → `services/execution/engine.py:892`） | 執行任務來源結果，未呼叫文字或語音收件。離線店未裝配此 handler，回 422。保留查核渠道 |
| 背景工作 | `scripts/run_full_v1.py:213–243` runtime 的 tick 分支依序處理 packages.consume／follow_up、booking.dispatch、receipts.collect、refunds.consume、runtime.tick。`services/application/receipts.py:114–135` collect → `services/fulfillment/service.py:856–895` dispatch_due_notifications → send_notification → delivery.review → Delivery.send → MessagingMock.send／receipt／lookup（現行：`scripts/run_full_v1.py:1017–1033` 經 `create_dev_application` 呼叫 `application._booking.dispatch`（`booking.py:Booking.dispatch`）與 `application._refunds.consume`（`refunds.py:Refunds.consume`），受管背景工作統一由 `http.py:592` `Application.run_worker` 承接；`receipts.py:114–139` → `fulfillment/service.py:888–893` `dispatch_due_notifications` → `send_notification`） | 出站 text_message，未呼叫文字收件或 VoiceService。`services/application/runtime.py:87–101`（現行 `runtime.py:90–101`）另查到期通知並由 WorkbenchService.run_worker_tick → ExecutionWorker.tick_work 處理發布。此處未裝配 RecoveryWorker，不能推定已停寫 |

### 每租戶、每渠道的取證與回復順序

1. **建清冊及回填。** 由部署清冊逐項列出預期 tenant、渠道、環境、帳號、版本與窗口，給每次覆核唯一 assessment_id，記錄原始查詢、時間上下界、事件水位及負責人。先備份，按租戶以原 conversation、case、session、來源事件與業務鍵建立新舊對照，回填 thread、channel session、事件和投影。保留 schema version、關聯、owner revision／epoch、授權與撤回歷史。逐渠道比對筆數、摘要、順序及孤兒，重跑不得增列。缺身分關聯、跨租戶、衝突及未對帳列均隔離，禁止補猜。
2. **停新寫入，保留查詢。** 在既有部署控制下逐一停止舊 caller 的新 mutation、派送與重試，核對所有副本、排程及舊版客戶端。已接通工作保留收尾及回執。對已裝配的 [RecoveryWorker](../../services/ops/recovery.py)，依 tenant、account、environment、publication.update、DISPATCH 替換 OperationPolicy.stopped_channels，保留 RECONCILE 的 publication.read。這只涵蓋該發布路徑，不能替文字、語音或普通 ExecutionWorker 證明停寫。無法證明任何一路已停即中止切換。共用對話入口的分租戶渠道開關、停止條件與回退判定見[放量手冊](./unified-conversation.md)，該開關不涵蓋上述舊 caller 及語音閘道。
3. **排空並查原鍵。** 對照 incident_report、積壓及來源清冊，清點 inbox、outbox、租約、通話、媒體、轉接、回呼、通知與延遲重試。逐筆用原 tenant、帳號、環境、operation 與 business operation key 到指定來源查證。PENDING 等來源審核，UNKNOWN 持續 lookup，均不得換鍵重送。按上節事故處理分領域核對結果、驗證及送達，來源不明或證據過期即保留阻擋。
4. **重播及比對。** 在隔離副本按水位與原 sequence 重建投影，禁止對外派送。依 `db/repository/outbox_inbox_repository.py:93` 的 tenant_id、connector_account_id、environment、producer、source_event_id 去重，保留原 raw_hash。同內容 PROCESSED 跳過，RECEIVED 走原收件恢復，異內容或 QUARANTINED 保留衝突。核對 thread 事件、channel_sequence、唯一 owner、案件及送達證據，重播兩次比對摘要與外部新增寫入零筆。
5. **回退或向前修復。** 若有雙回覆、漏事件、舊 owner 回寫或結果不明，維持停寫，保存增量及現場證據，先排空與查核。確認舊版能讀新資料且無未決操作後，才按原卡授權回切既有版本、從核定水位補播並核對單一 owner。若 schema 不相容或外部已成交，保留現有帳本，向前修復映射與投影並重驗，禁止以舊備份覆寫新交易。兩路都須重新檢查授權、窗口與回復演練，經原卡核准才分批恢復寫入。

### 唯讀證據與驗收紀錄

依步驟 1 的部署清冊建立獨立的 `expected`，每項為唯一的 `(tenant_id, channel, assessment_id)` 元組。保留原始列供偵測重複，不可先去重或從收到的快照反推清冊。將已核實的 `RetirementEvidence` 一次交給[整批入口](../../services/ops/retirement.py)。

```python
from services.ops.retirement import assess_retirement_inventory

expected = [("north", "DIRECT", "window-3"), ("south", "DIRECT", "window-3")]
result = assess_retirement_inventory(snapshots, expected=expected)
by_scope = dict(result.groups)
```

1. 先查 `result.blockers`。遇到 `EMPTY_INVENTORY`、`INVALID_SCOPE` 或 `INVALID_SNAPSHOT_SCOPE`，回查部署清冊或快照來源。三個識別值均須為無首尾空白的非空字串。
2. 按完整鍵查 `by_scope[key].blockers`。遇到 `MISSING_SNAPSHOT`，保留缺列並補取同組完整快照。遇到 `DUPLICATE_EXPECTED_SCOPE`、`AMBIGUOUS_SNAPSHOT` 或 `UNEXPECTED_SNAPSHOT`，隔離衝突或清冊外資料，向來源核對唯一版本，不挑列、不拼接。修正後重跑整批。
3. 只有 `result.ready_for_review` 為真才送人工覆核。每組沿用 `assess_retirement`。每個批次的證據包須保留 caller 清冊、回填差異、停寫確認、重播及回退紀錄。函式不連線、不驗證外部憑證真偽，也不修改政策或執行退役。

- remaining_callers 計仍可走舊入口的呼叫端。calls 取完整窗口內所有舊入口請求，含失敗與重試。必須有 RUNTIME 來源及 runtime_ref 指向同批次的現場查詢，覆蓋各副本、路由及背景工作，確認收集器正常且無缺段。靜態搜尋零命中、抽樣未見、無資料或日誌中斷一律留缺證。#285 的 structured_operation_log 不提供渠道統計，須以受控關聯資料核對渠道，不寫訊息、音訊或原鍵到日誌。
- in_flight、pending、unknown 分別取未排空事件、待審與未知操作。五項計數均須明確為整數零，writes_stopped、migration_verified、replay_verified、rollback_verified 均須有同批證據才填 True。缺值、非法值、正數或未確認均列 blockers。ready_for_review 只代表可送人工覆核。
- #312 新增單組判定，無舊版行為缺陷重現。[合成測試](../../tests/full_v1/ops/test_retirement.py) 於 `ece7fc5b02d057d71ec23e7515ab9d705d05c8fb` 執行 `python -m pytest -q tests/full_v1/ops/test_retirement.py`，51 通過、退出 0，含零值、缺證、活動、靜態來源、跨租戶／渠道／批次、重複列及輸入不變。最終版本以本卡 handoff、PR head、Codex2 獨審及同 SHA CI 對照，重跑 `python -m pytest -q tests/full_v1/ops` 和 `python3 scripts/validate_repository.py`。本卡未操作資料庫、真實供應商或現役環境。


#### FV1-RECOVERY-CANARY-DEV-14 整批驗收

基線 `35ac8f88b446dd6057e5234107e4288efc0e1789` 已含 #312 單組檢查及 #388 文字收件接續指標。後者不能證明舊入口已排空。以 `git grep -nE 'assess_retirement|RetirementEvidence'` 核對，基線僅有本手冊、判定模組及單組測試。

| 觸發情境 | 正式入口與[合成回歸](../../tests/full_v1/ops/test_retirement_inventory.py) | 核對結果 |
| --- | --- | --- |
| 上例只收到 north 合格快照 | 基線用 `python3` 對收到的唯一鍵呼叫 `assess_retirement`，斷言不可送審失敗（退出 1）。對照預期第二鍵可見缺件 | `0c1ade82` 的 `test_missing_expected_group_blocks_even_when_received_snapshot_passes` 確認 south 為 `MISSING_SNAPSHOT`，整批阻擋。兩份退役測試檔合計 52 通過，退出 0 |
| 空表、非法鍵、重複及跨組資料 | `assess_retirement_inventory` 核對清冊與快照 | 缺列、衝突及額外列均阻擋，互補殘列不能合成 |
| 活動、缺證或未確認 | `test_group_preserves_single_assessment_and_isolation` 對照單組函式 | 保留原阻塞，不污染相鄰組 |
| 完整、換序與單次迭代 | `test_complete_inventory_is_order_independent_with_one_shot_inputs` | 結果一致，只可人工覆核 |

本機 `python3 -m pytest -q tests/full_v1/ops` 共 197 通過，退出 0。最終候選 SHA、重跑結果及 `python3 scripts/validate_repository.py` 退出碼見本卡 handoff，Claude 獨審與 hosted CI 依同版 PR 記錄。合併後將 merge SHA 和去識別結果接回母卡 FV1-RECOVERY-CANARY 本節的退役證據包。合成測試未操作資料庫、供應商或現役環境，啟用政策與外部驗收仍由母卡處理。

## FV1-RECOVERY-CANARY-DEV-17　還原後對話收件投影歷史與重播冪等

本卡 `FV1-RECOVERY-CANARY-DEV-17` 從最新 `origin/dev`（基線 `a8f37799e9b480d0a84bc2016fbefc355ae385bb`）接續，只做可獨立驗證的開發，不代行外部操作、不改原卡 `FV1-RECOVERY-CANARY` 或其候選。先確認既有演練（上方 13 步，`verify_billing_restore_and_replay` 之後直接進入 `restart_reconcile_first_check`）未曾以正式對話收件入口建立過任何對話資料，因此還原後也從未對 `conversation_thread`、`channel_conversation`、`channel_session`、`conversation_event`、`inbox_event` 做過任何跨 `pg_dump`/`pg_restore` 的一致性或重播核對——這些表完全不在 `TENANT_SCOPED_TABLES` 快照或任何步驟的查核範圍內，缺列、錯置或重複事件都不會被現行報告攔下。

修復方式：在既有單一 `run_rehearsal`／`_launch` 備份還原流程內新增第 10 步 `verify_conversation_projection_restore_and_replay`（原 13 步整體後移為 14 步），不另建平行還原入口。`seed_synthetic_operations` 改為同時以正式 [services.conversations.ingress.receive_verified_text_inbound](../../services/conversations/ingress.py)（`canonical_projection=True`，與 [tests/db/full_v1_recovery/test_inbound_metrics.py](../../tests/db/full_v1_recovery/test_inbound_metrics.py) 的正式收件入口一致）為 `tenant_a`、`tenant_b` 各自同一主線建立兩筆共用 `CONVERSATION_ACCOUNT_ID`、各自獨立 `CONVERSATION_SOURCE_EVENT_ID`／`CONVERSATION_SOURCE_EVENT_ID_2` 且內容不同的對話收件；`TENANT_SCOPED_TABLES` 新增 `source_account`、`conversation_thread`、`channel_conversation`、`channel_session`、`conversation_event`、`inbox_event` 六張表，沿用 [tests/db/full_v1_recovery/test_billing_restore.py](../../tests/db/full_v1_recovery/test_billing_restore.py) 的隔離雙庫、按 `thread_id`／`inbox_event_id` 等穩定唯一鍵比較的做法，新增 [tests/db/full_v1_recovery/test_conversation_projection_restore.py](../../tests/db/full_v1_recovery/test_conversation_projection_restore.py) 補驗全欄位一致與 CONFLICT 隔離。新步驟邏輯：

- `_seed_conversation_inbound` 在同一主線以兩個獨立 `source_event_id`（`CONVERSATION_SOURCE_EVENT_ID`／`_2`）各建立一筆不同內容的訊息（`合成旅客詢問（{label}）第1/2則`），`raw_source` 納入 `text` 使 `raw_hash` 隨內容變動。`receive_verified_text_inbound` 內部的 `store_transaction`（[services/conversations/ingress.py:386-414](../../services/conversations/ingress.py)）在收件成功後即提交並回到 `IDLE`，其 `SET LOCAL app.tenant_id`（[db/repository/db.py:37-49](../../db/repository/db.py)）隨之失效；原本在交易外裸查 `content_hash` 會被 `conversation_event` 的 `store_scope`（經 [0015_conversation_thread.up.sql:168-174](../../db/migrations/0015_conversation_thread.up.sql) 依賴 [0014_full_v1.up.sql:33-40](../../db/migrations/0014_full_v1.up.sql) 的 `visible_store`）判定不可見而回傳 `None`，對 `None[0]` 取索引即丟出例外，且裸查本身會開一個隱式交易使下一次 `receive_verified_text_inbound` 不滿足 `IDLE` 要求（[services/conversations/ingress.py:317](../../services/conversations/ingress.py)）。修正為以 `full_v1.store_transaction(conn, tenant_id=tenant_id, actor_id=REHEARSAL_ACTOR)` 開一個獨立、有租戶與操作者範圍的短交易讀回，離開後再收下一則，不包住 `ingress` 本身也不繞過 RLS。還原後逐筆（依 `sequence` 排序）核對 `conversation_event` 與對應 `inbox_event` 的完整身分元組（`event_id`、`thread_id`、`session_id`、`inbox_event_id`、`account_id`、`sequence`、`channel_sequence`、`content_hash`）與 `processing_status=PROCESSED`，不是只核對固定單筆 `sequence=1`；另外以 id 查 `channel_conversation.external_ref`、`channel_session.provider_ref` 核對房間／連線實際綁定（`thread_id`、`account_id`／`conversation_id`、`channel`）與原收件一致，不只核對 id 本身。在不加 `tenant_id` 篩選、僅按共用帳號與來源識別碼查詢下，兩租戶各自僅查見自己的一筆，證明僅靠 RLS 隔離、歷史內容與事件順序未被還原破壞。
- 以新連線分別對兩租戶的兩則訊息各自重播兩次（共 4 次／租戶），`receive_verified_text_inbound` 皆須回傳 `DUPLICATE` 且 `inbox_event_id` 不變；重播後 `_fetch_conversation_replay_facts` 沿用與還原查核相同的 `_fetch_conversation_restore_facts` 全欄位事實（事件完整身分元組、收件關聯、room/session 綁定、`outbox_event` 的 `dispatch_attempts`／`published_at` 未派送事實），再加上 `outbox_event`（依 `thread_id`）的 `id` 集合，皆與原收件時完全相同（未被新增、遺漏、換序、等量替換，也沒有同一識別碼下的內容、序號、綁定或派送狀態被竄改），證明冪等、無新增 canonical event、重複回覆派送或外部派送。
- `test_conversation_projection_restore.py` 的 `test_conversation_projection_full_column_integrity_and_conflict_rejection` 另外重跑一次同一支 `scripts/full_v1_recovery.py`，補強正式演練未逐欄核對的部分：(1) `source_account`、`conversation_thread`、`channel_conversation`、`channel_session`、`conversation_event`、`inbox_event`、`outbox_event` 全欄位（含兩筆訊息的 `envelope`、`raw_payload`、`raw_hash`、`dispatch_attempts`／`published_at`）在來源與還原後完全一致；(2) 還原後以新連線對主線第一則訊息的來源識別碼送出內容不同的重播，驗證耐久 inbox 以 `CONFLICT` 隔離原事件（原收件轉 `QUARANTINED`）且不建立新 canonical event，主線第二則訊息與租戶 B 的對照對話皆不受影響，證明錯誤內容／重複事件會被攔下而非靜默接受；此測試亦是驗證上述 `_seed_conversation_inbound` 讀回修正後兩租戶兩則訊息皆能以 `CREATED` 完成收件並完整還原的唯一同庫路徑。
- `step_verify_conversation` 內還原後的身分核對與重播後的身分序列核對，分別抽成 `_verify_conversation_restore_identity`、`_verify_conversation_replay_integrity` 兩個共用查核入口；兩者皆呼叫共用的 `_require_conversation_identity_facts`（事件完整身分元組、收件關聯、room/session 綁定、outbox 派送狀態），使重播後的核對深度與還原後相同，而非只比對事件與 outbox 的 id 集合。`_fetch_conversation_restore_facts` 新增查詢 `outbox_event` 的 `dispatch_attempts`／`published_at`（同一 id 下應維持合成路徑未派送的 `0`／`NULL`），供還原與重播共用核對；`outbox_ids` 集合驗證保留不變。各自內部呼叫可替換的 `_fetch_conversation_restore_facts`／`_fetch_conversation_replay_facts` 取得查核事實，正式演練與反例測試呼叫同一入口，不是各自重寫比對邏輯。`_snapshot_tenant_db` 對 `channel_conversation`、`channel_session` 新增逐欄位鍵值（原僅計數），使租戶 B 不變條件的比對也能查出同 id 下 `external_ref`／`provider_ref` 被改值。
- 十六則各自獨立的反例（`test_conversation_projection_restore.py`）以 `monkeypatch` 置換上述 `_fetch_*` 取得查核事實的函式，直接餵入損毀後的查核輸入呼叫正式入口本身，逐項斷言 `StartupError` 與對應原因訊息，且正常查核事實仍會通過（不拋出）：還原身分核對八則——`test_restored_conversation_event_missing_row_fails_projection_verification`（缺列：主線筆數少於種子訊息數 → 拋出「主線事件筆數不符」）、`test_restored_duplicate_canonical_event_fails_projection_verification`（重複事件：主線筆數多於種子訊息數 → 同樣拋出「主線事件筆數不符」）、`test_restored_inbox_event_wrong_account_linkage_fails_projection_verification`（錯誤關聯：其中一筆 `inbox` 列的 `connector_account_id` 換成另一帳號 → 拋出「收件帳號關聯或狀態不符」）、`test_restored_reordered_conversation_history_fails_projection_verification`（歷史換序：筆數不變但依 `sequence` 排序出的事件列順序互換 → 拋出「事件識別、序號或內容摘要不符」）、`test_restored_tampered_conversation_content_fails_projection_verification`（內容竄改：身分、序號與筆數皆正常但其中一則 `content_hash` 被置換 → 同樣拋出「事件識別、序號或內容摘要不符」）、`test_restored_tampered_room_binding_fails_projection_verification`（房間綁定竄改：`channel_conversation` 的 id 未變但 `external_ref` 被改值 → 拋出「對話房間綁定」）、`test_restored_tampered_session_binding_fails_projection_verification`（連線綁定竄改：`channel_session` 的 id 未變但 `provider_ref` 被改值 → 拋出「對話連線綁定」）、`test_restored_dispatch_state_changed_fails_projection_verification`（派送狀態改變：其中一則對應 `outbox_event` 的 `dispatch_attempts`／`published_at` 已從未派送變動，id 集合不變 → 拋出「對話回覆派送狀態已變動」；對應 Codex 退修指出的落漏：舊版還原查核從未讀取派送簿記欄位）；重播身分核對八則——`test_restored_missing_replay_event_fails_projection_verification`（重播後主線事件身分序列少一筆 → 拋出「對話主線事件筆數不符」）、`test_restored_reordered_replay_events_fails_projection_verification`（筆數不變但順序被對調 → 拋出「事件識別、序號或內容摘要不符」）、`test_restored_replay_tampered_content_with_same_event_id_fails_projection_verification`（重播後同一事件 id 下 `content_hash` 被改值，id／序號／筆數皆正常 → 拋出「事件識別、序號或內容摘要不符」；對應 Codex 退修指出的落漏：舊版重播查核只取事件 id 清單，讀不到同 id 下內容被竄改）、`test_restored_replay_tampered_channel_sequence_with_same_event_id_fails_projection_verification`（重播後同一事件 id 下 `channel_sequence` 被改值 → 同樣拋出「事件識別、序號或內容摘要不符」）、`test_restored_replay_tampered_room_binding_with_same_id_fails_projection_verification`（重播後 `channel_conversation` 的 id 未變但 `external_ref` 被改值 → 拋出「對話房間綁定」；對應 Codex 退修指出舊版重播查核完全不讀 room/session 綁定）、`test_restored_duplicate_reply_dispatch_fails_projection_verification`（重複派送：`outbox_event` 的 `id` 集合多出一筆 → 拋出「對話回覆派送事件被新增、遺漏或替換」）、`test_restored_outbox_identity_substituted_fails_projection_verification`（outbox 身分被等量替換：集合大小不變但其中一個 `id` 被換成別的識別碼 → 同樣拋出「對話回覆派送事件被新增、遺漏或替換」）、`test_restored_replay_dispatch_state_changed_fails_projection_verification`（重播後派送狀態改變：outbox id 集合與主線事件身分序列皆正常，但其中一則對應 `outbox_event` 的 `dispatch_attempts`／`published_at` 已從未派送變動 → 拋出「對話回覆派送狀態已變動」；對應 Codex 退修指出的落漏：舊版重播查核只取排序後事件 id 與 outbox id 集合，讀不到同 id 下派送簿記欄位被改動，例如同一事件被 `mark_outbox_published` 寫入兩次）。十六則皆離線執行（不需實際 PostgreSQL），不停用任何資料庫觸發器，也不僅止於比較快照差異；另兩則基準測試（`test_conversation_restore_identity_passes_on_normal_restore_facts`、`test_conversation_replay_integrity_passes_on_normal_replay_facts`）確認正常查核事實不觸發例外。
- `docs/operations/full-v1-recovery.md` 第 10 步敘述（上方「演練流程、查核順序與實測／模擬邊界」一節）原仍停留在 Codex 第一輪退修前的舊版（各一筆、`sequence=1`、每租戶兩個 `DUPLICATE`），會誤判正確報告；已改寫為與現況程式一致（兩筆訊息、雙序號 1/2、outbox 未派送狀態、每租戶四個 `DUPLICATE`）。`tests/full_v1/ops/test_recovery_runbook_steps.py` 新增 `check_conversation_step_detail`（核對第 10 步敘述含上述現況關鍵字且不含舊版關鍵字），由既有 `check_steps` 呼叫；`test_rejects_stale_runbook` 新增 `stale_conversation_detail` 參數，將現行正確敘述局部還原為舊版文字，證明 `check_steps` 現在會以 `AssertionError` 攔下，而非只核對步驟名稱與順序。
- `verify_restore_counts_and_keys`、`verify_rls_and_affected_operations`、`verify_billing_restore_and_replay` 與後續 `restart_reconcile_first_check`／`restart_replay_1`／`restart_replay_2`／`verify_invariants_and_tenant_b` 的既有斷言與步驟邏輯不變，只因步數後移調整編號與 `tests/full_v1/ops/test_recovery_runbook_steps.py`、`test_restore_rehearsal.py` 既有略過計數斷言（12→13、11→12）。

### 驗收與證據對照表（AI Collaboration Guide §0.7）

| 驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| 1. 隔離雙庫透過正式收件入口建立兩租戶合成對話並在實際 `pg_dump`/`pg_restore` 後逐筆核對 inbox、thread、session、event 及關聯識別碼 | `scripts/full_v1_recovery.py`（`_seed_conversation_inbound` 讀回改用 `full_v1.store_transaction` 的租戶／操作者範圍短交易；`_build_text_verifier`、`_NoOpContinuationResolver`、`TENANT_SCOPED_TABLES` 新增六張表、`step_verify_conversation`、`_fetch_conversation_restore_facts`（新增 room/session 綁定事實）、`_verify_conversation_restore_identity`、`_require_conversation_identity_facts`）；`tests/db/full_v1_recovery/test_conversation_projection_restore.py` | Codex 第二輪退修指出：`receive_verified_text_inbound` 的 `store_transaction` 提交後 `app.tenant_id` 失效，舊版裸查 `content_hash` 會被 RLS 判定不可見（`fetchone()` 回 `None`，`None[0]` 丟出例外）且裸查會留下隱式交易使下一次收件不滿足 `IDLE` → 修正為獨立短交易讀回，兩租戶兩則訊息皆能以 `CREATED` 完成收件並逐欄核對來源與還原後完全一致（含新增的房間／連線實際綁定） | `/tmp/fv1venv/bin/python3 -m pytest tests/db/full_v1_recovery/ --collect-only -q`（exit 0，104 collected，0 import error）；`python3 -m py_compile scripts/full_v1_recovery.py tests/db/full_v1_recovery/test_conversation_projection_restore.py tests/db/full_v1_recovery/test_restore_rehearsal.py tests/full_v1/ops/test_recovery_runbook_steps.py`（exit 0） | 本 VM 無 PostgreSQL 16 伺服端、無 `psql`/`pg_dump`/`pg_restore`（`command -v` 均為 127）、無網路安裝依賴；上述 RLS 分析為靜態定位搭配 `require()` 邊界推導，實際雙庫備份還原、讀回修正後兩租戶皆 `CREATED` 與逐欄比對須由同版 hosted CI `db-repository-tests`（`pytest tests/db -v`）實跑確認 |
| 2. 還原後以新連線重播同一來源事件兩次均取回原收件結果且沒有新增 canonical event、重複回覆或外部派送 | `scripts/full_v1_recovery.py`（`step_verify_conversation` 重播迴圈，對每則訊息各以 `T_REPLAY_1`/`T_REPLAY_2` 重播、`_fetch_conversation_replay_facts`（沿用 `_fetch_conversation_restore_facts` 全欄位事實＋`outbox_ids`）、`_verify_conversation_replay_integrity`（沿用共用的 `_require_conversation_identity_facts`））；`tests/db/full_v1_recovery/test_restore_rehearsal.py`（驗收 6 區塊） | Codex 第二輪退修指出：舊版重播查核只取排序後事件 id 清單與 outbox id 集合，同一事件 id 下內容摘要、雙序號或 room/session 綁定被改值不會被讀到（離線 probe 已證實舊版仍會通過）→ 修正後重播查核與還原查核共用同一組全欄位事實，兩筆訊息各重播兩次皆回傳 `DUPLICATE`、`inbox_event_id` 不變，且事件完整身分、兩種序號、內容摘要、room/session 綁定與 `outbox_event` 的 `id` 集合皆與原收件時相同 | 同上；另見 `docs/operations/full-v1-recovery.md` 第 10 步文字核對（本提交） | 同上，須 hosted `db-repository-tests` 實跑 `verify_conversation_projection_restore_and_replay` 步驟 |
| 3. 不同租戶的同來源識別碼保持隔離且歷史內容和事件順序皆保留 | `scripts/full_v1_recovery.py`（雙租戶共用 `CONVERSATION_ACCOUNT_ID`、各自獨立 `CONVERSATION_SOURCE_EVENT_ID`/`CONVERSATION_SOURCE_EVENT_ID_2`、不加 `tenant_id` 篩選的跨租戶查詢核對） | 同上 → 兩租戶各自僅查見自己的兩筆、`thread_id`/`event_id`/`inbox_event_id` 互不相同，依 `sequence` 排序的完整身分元組與內容摘要與還原前一致 | 同上 | 同上 |
| 4. 驗證缺列、錯誤關聯及重複事件能被查核攔下並保留既有計費及其他復原斷言 | `scripts/full_v1_recovery.py`（共用查核入口 `_require_conversation_identity_facts`、`_verify_conversation_restore_identity`、`_verify_conversation_replay_integrity`；`_fetch_conversation_restore_facts` 新增 `outbox_dispatch`（`dispatch_attempts`／`published_at`）未派送事實；`_snapshot_tenant_db` 的 `channel_conversation`／`channel_session` 新增逐欄位鍵值）；`tests/db/full_v1_recovery/test_conversation_projection_restore.py`（CONFLICT 衝突探測區塊；共 16 則獨立反例：還原八則 `test_restored_conversation_event_missing_row_fails_projection_verification`、`test_restored_duplicate_canonical_event_fails_projection_verification`、`test_restored_inbox_event_wrong_account_linkage_fails_projection_verification`、`test_restored_reordered_conversation_history_fails_projection_verification`、`test_restored_tampered_conversation_content_fails_projection_verification`、`test_restored_tampered_room_binding_fails_projection_verification`、`test_restored_tampered_session_binding_fails_projection_verification`、`test_restored_dispatch_state_changed_fails_projection_verification`；重播八則 `test_restored_missing_replay_event_fails_projection_verification`、`test_restored_reordered_replay_events_fails_projection_verification`、`test_restored_replay_tampered_content_with_same_event_id_fails_projection_verification`、`test_restored_replay_tampered_channel_sequence_with_same_event_id_fails_projection_verification`、`test_restored_replay_tampered_room_binding_with_same_id_fails_projection_verification`、`test_restored_duplicate_reply_dispatch_fails_projection_verification`、`test_restored_outbox_identity_substituted_fails_projection_verification`、`test_restored_replay_dispatch_state_changed_fails_projection_verification`；及兩則基準通過測試）；`tests/db/full_v1_recovery/test_restore_rehearsal.py`（計費驗收 5 與其餘步驟斷言原樣保留）；`tests/full_v1/ops/test_recovery_runbook_steps.py`（新增 `check_conversation_step_detail` 與 `test_rejects_stale_runbook[stale_conversation_detail]`） | Codex 第二輪退修指出舊版重播查核只比事件與 outbox 的 id 集合，離線 probe 證實固定 id 集合後改 `content_hash` 或 `channel_sequence` 仍會通過，`_snapshot_tenant_db` 對 `channel_conversation`／`channel_session` 僅計數也無法查出同 id 下 `external_ref`／`provider_ref` 被改值 → 新版讓 `_verify_conversation_replay_integrity` 呼叫與還原查核相同的 `_require_conversation_identity_facts`（含 room/session 綁定），並補 5 則新反例（還原房間／連線綁定竄改各 1 則、重播同 id 下內容／序號／房間綁定竄改各 1 則）。Codex 第三輪退修續指出：(1) `_fetch_conversation_replay_facts` 只取 `outbox_event.id` 集合，`step_verify_conversation` 據此回報 `replay_no_duplicate_dispatch=true`，但同一 id 下 `dispatch_attempts`／`published_at` 被改動（例如 `mark_outbox_published` 被呼叫）不會被讀到 → 新增 `outbox_dispatch` 事實與對應核對，補還原／重播各一則派送狀態改變拒絕回歸；(2) 文件第 10 步敘述仍停留在各一筆、`sequence=1`、每租戶兩個 `DUPLICATE` 的舊版，`check_steps` 對此舊文字仍會通過 → 已改寫敘述並新增 `check_conversation_step_detail` 攔下。逐項斷言 `StartupError` 與訊息（「主線事件筆數不符」／「收件帳號關聯或狀態不符」／「事件識別、序號或內容摘要不符」／「對話房間綁定」／「對話連線綁定」／「對話回覆派送事件被新增、遺漏或替換」／「對話回覆派送狀態已變動」），正常查核事實則維持通過（不拋出）；不停用任何觸發器；`verify_billing_restore_and_replay` 等既有斷言未改動 | `/tmp/fv1venv/bin/python3 -m pytest tests/db/full_v1_recovery/test_conversation_projection_restore.py -v -k "not full_column_integrity"`（exit 0，18 passed，離線執行無需 PostgreSQL）；`/tmp/fv1venv/bin/python3 -m pytest tests/full_v1/ops/test_recovery_runbook_steps.py -v`（exit 0，7 passed，步數維持 14 的動態核對不變，新增 `stale_conversation_detail` 反例）；`/tmp/fv1venv/bin/python3 -m pytest tests/db/full_v1_recovery/ --collect-only -q`（exit 0，104 collected） | 本 VM 無 PostgreSQL，`test_conversation_projection_full_column_integrity_and_conflict_rejection`（全欄位一致性、CONFLICT 衝突探測與讀回修正後兩租戶皆 `CREATED` 的同庫整合驗證）仍須 hosted CI `db-repository-tests` 實跑確認 |
| 5. 同版執行 PostgreSQL 16 復原測試、適用回歸及 repository validation 並取得獨審與 CI 證據 | 全部上述變更（`scripts/full_v1_recovery.py`、`tests/db/full_v1_recovery/test_conversation_projection_restore.py`、`tests/full_v1/ops/test_recovery_runbook_steps.py`、`docs/operations/full-v1-recovery.md`） | — | 本機（exit 0）：`python3 scripts/validate_repository.py`（1246 連結、12 份原始檔、5 份 JS）；`python3 -m py_compile` 全部四份受影響檔（exit 0）；`/tmp/fv1venv/bin/python3 -m pytest tests/ -m "not db" --ignore=tests/db -q`（exit 0，5153 passed, 0 failed, 1422 warnings, 607.82s）；`git diff --check`（exit 0） | PostgreSQL 16 `db-repository-tests`（`pytest tests/db -v`）待候選 SHA push 後由同版 hosted CI 產出；本機無 PG 用戶端無法實跑雙庫測試，不假造通過 |

### 本卡接回位置

- 本卡僅在既有單一演練腳本與手冊內新增對話收件投影的還原與重播查核，未新建平行還原入口、未改動 `#406` 既有寫入範圍（`services/conversations/*`、`clients/*`）、未操作任何真實渠道或供應商。
- Reviewer（`Codex`）核對本節證據表與候選差異後，由同版 hosted CI `db-repository-tests` 的 `pytest tests/db -v` 結果確認第 10 步與既有 13 步全數 `passed`，再將候選 PR、merge SHA 與該次 CI job 接回母卡 `FV1-RECOVERY-CANARY` 的對話收件復原證據。真實渠道、供應商與現場驗收仍由原卡 `FV1-RECOVERY-CANARY` 處理。

## FV1-RECOVERY-CANARY-DEV-18　還原後回覆租約與舊 epoch 攔截

本卡基線為 `ae9af9d`，只新增 [test_owner_lease_restore.py](../../tests/db/full_v1_recovery/test_owner_lease_restore.py) 與本節，未改正式程式、`scripts/full_v1_recovery.py` 或上方 14 步演練。基線的還原測試未涵蓋 `reply_lease`，本卡補上這段驗證，沒有發現需修正的正式程式缺陷。

測試在來源庫以正式 `apply_thread_event` 為兩租戶各走 REQUEST、QUEUE、NO_ANSWER、CLAIM。租戶 A 停在 epoch 4 的 `HUMAN_ACTIVE`，其 Case 仍由 AI 回覆。租戶 B 再經 RETURN 與 RESUME 回到 epoch 6 的 `AI_ACTIVE`。epoch 1 由正式 `append_lease` 建立，因為首筆租約沒有前一狀態可轉移。關閉來源連線後執行 `pg_dump` 與 `pg_restore`，其後每次核對都用目標庫新連線。兩個案例各自使用一組全新的隔離雙庫。

在符合前述隔離條件的 PostgreSQL 16 環境設定 `ENG02_ADMIN_DATABASE_URL` 後執行下列命令。未設定時案例會略過，略過不算通過。

```bash
python -m pytest tests/db/full_v1_recovery/test_owner_lease_restore.py \
  tests/db/full_v1_recovery/test_reply_fence_metrics.py \
  tests/db/full_v1_recovery/test_restore_rehearsal.py -v
python3 scripts/validate_repository.py
```

### 驗收與證據對照表

案例一為 `test_restored_lease_history_owner_and_tenant_isolation`，案例二為 `test_restored_epoch_fences_replies_replays_and_resume`。

| 驗收項 | 案例與正式入口 | 核對結果 |
| --- | --- | --- |
| 1. 租約歷史與 Thread.LeaseEvent 一致 | 案例一，`apply_thread_event` | 兩租戶的 `reply_lease` 與 `outbox_event` 全欄位相同。租約為 4 與 6 列，租約事件為 4 與 6 筆。反例在可回滾交易內以暫存 view 遮住最新 epoch，同一比對函式指出 `reply_lease` 不符，未停用觸發器 |
| 2. 單一現任 owner | 案例一，`locked_lease`、`lock_case_leases` | 每條 Thread 只有一筆現任租約，owner、epoch 與狀態等於備份當下。同一 epoch 寫入第二個 owner 遭主鍵拒絕 |
| 3. 攔截舊 AI epoch | 案例二，`queue_customer_reply`、`commit_ai_reply` | Case 仍可回覆時，epoch 1 兩次嘗試都遭拒並各留一筆 `STALE_OWNER_EPOCH`。拒絕後照常提交交易，回覆 outbox 仍為零筆 |
| 4. 重播 LeaseEvent | 案例二，`apply_thread_event` | 原事件由 epoch 檢查拒絕，同一 `event_id` 改帶目前 epoch 則以 `replayed event` 拒絕。兩租戶及交還後合計 28 次，租約列與 outbox 不變 |
| 5. 交還後只有新 epoch 可回覆 | 案例二，`take_over_work`、RETURN、`return_work_to_ai` | epoch 1 至 5 全部遭拒，epoch 6 入列一次。同一回覆重送遭 outbox 主鍵拒絕，舊 epoch 在入列後仍遭拒 |
| 6. 跨租戶隔離 | 案例一，`locked_lease`、`apply_thread_event`、`append_lease` 及直接 SQL | 雙向讀取看不到對方租約，變更均遭拒，雙方內容不變。同一事件在所屬租戶可成立，確認拒絕來自租戶範圍 |
| 7. 同版檢查與獨審 | 全部變更 | 測試提交 `dacae0ca92410a6b88e2cdd319b83e4d3046dcff` 的結果見下方。最終候選 SHA、同版 CI 與 Antigravity2 獨審以本卡 PR 及 handoff 為準 |

### 執行結果與限制

- 測試提交 `dacae0ca` 的 [hosted run 51097761790](https://github.com/ajoe734/travel-ai-platform/actions/runs/51097761790) 於 PostgreSQL 16.16 執行 `pytest tests/db -v`，工作 `db-repository-tests` 為 1327 通過、0 失敗、0 略過，兩個新案例及上述兩份既有測試均在其中。
- 本機 `python3 scripts/validate_repository.py` 退出 0。本機沒有 PostgreSQL，兩個新案例只完成收集，執行時均略過。
- 認領證據、身分證明與外部來源讀取為合成資料。DEV-18 的租約到期設在 2099 年，只涵蓋未到期的租約。停機期間到期的處理見下方 [DEV-19](#fv1-recovery-canary-dev-19還原後遇到到期租約的攔截與停用)。
- `STALE_OWNER_EPOCH` 是 INFO 日誌觀測，不能當作耐久稽核。真實渠道、現場放量、零流量取證及正式環境還原均未執行。

### 本卡接回位置

合併後將 merge SHA 與同版 `db-repository-tests` 工作接回母卡 `FV1-RECOVERY-CANARY` 的 `recovery_drill` 證據。母卡的三項驗收另行收證，本卡不代為完成。

## FV1-RECOVERY-CANARY-DEV-19　還原後遇到到期租約的攔截與停用

本卡基線為 `f389a1d`，新增 [test_owner_lease_expiry_restore.py](../../tests/db/full_v1_recovery/test_owner_lease_expiry_restore.py) 與本節，並將 [test_owner_lease_restore.py](../../tests/db/full_v1_recovery/test_owner_lease_restore.py) 的雙庫準備、首筆租約與事件數改為可由呼叫端指定，DEV-18 的斷言不變。未改正式程式或上方 14 步演練。

備份保留的是租約的絕對期限。停機時間超過剩餘期限時，還原後的現任租約已經到期，owner、epoch 與狀態看起來仍然正常。到期不會自動產生新的租約列，AI 與真人都不能繼續使用這條 Thread，直到正式 EXPIRE 將它停用。

### 查核順序與停用方式

1. **先停入口。** 維持 AI 回覆、真人認領與派送停用，確認連線指向還原後的目標庫。
2. **核對歷史。** 依租戶比對 `reply_lease` 與 `outbox_event`，確認租約列與 `Thread.LeaseEvent` 等於備份當下。內容不符時停止，不要先停用租約。
3. **以資料庫時鐘判定到期。** 在 `store_transaction` 內用 `locked_lease` 讀每條 Thread 的最新租約，與 `database_now` 比較。不要使用操作者電腦或應用主機的時間，也不要只看 `state`。
4. **未到期者不動。** 期限前送出的 EXPIRE 會以 `expiry fence` 拒絕。這些 Thread 依 DEV-18 的 epoch 規則接續。
5. **到期者單次停用。** 由獲授權的人員以 `POST /v1/threads/{thread_id}/expire` 送出，`expected_epoch` 取自剛讀到的租約，`Idempotency-Key` 使用新的 UUID，並指定含時區的 `suspended_until`。這個期限要涵蓋後續人工處理所需時間。attempt 與操作人由伺服器填入。
6. **遇拒先重讀。** HTTP 409 可能表示另一個程序已完成停用。重讀 `timeline` 的 `header.ownership`，已是 `SUSPENDED` 且 `expires_at` 尚未到期就停止，不要改用新 epoch 重送。
7. **核對結果。** 每條 Thread 應只增加一列租約及一筆 `Thread.LeaseEvent`，epoch 加一，owner、交接 attempt 與認領證據保留，且沒有新的 `Conversation.CustomerReplyRequested`。
8. **處理完成後關閉。** 在 `suspended_until` 之前以 `POST /v1/threads/{thread_id}/close` 關閉。需要繼續服務的旅客交由人員以既有流程聯繫。
9. **停用期限也過期時再停用。** 逾期的 `SUSPENDED` 不能直接關閉。先確認資料庫時鐘已越過 `suspended_until`，再以目前 epoch、新的 `Idempotency-Key` 與新的未來期限重做第 5 至第 7 步，然後在新期限內關閉。

不要改寫或刪除既有租約列、延長 `expires_at`、停用觸發器或調整資料庫時鐘，讓到期租約恢復可用。

### 驗收與證據對照表

案例一為 `test_lease_expired_during_downtime_rejects_replies_and_handoffs`，案例二為 `test_concurrent_expire_suspends_once_and_keeps_ai_silent`。兩者各用一組全新的隔離雙庫，每次遭拒後照常提交交易，再以新連線核對內容。

| 驗收項 | 案例與正式入口 | 核對內容 |
| --- | --- | --- |
| 1. 三種短效租約並在到期前備份 | 共用 fixture，`append_lease`、`apply_thread_event` | 租戶 A 的三條 Thread 停在 `AI_ACTIVE`、`HUMAN_QUEUED`、`HUMAN_ACTIVE`，期限為來源庫 `database_now` 加 30 秒。備份前及還原完成後各確認一次來源庫時鐘仍早於期限 |
| 2. 到期且歷史一致 | 案例一，`locked_lease`、`database_now` | 以 60 秒為上限等待目標庫時鐘越過期限，再比對 `reply_lease` 與 `outbox_event` 全欄位 |
| 3. 到期後回覆、認領與交還遭拒 | 案例一，`queue_customer_reply`、`apply_thread_event` | 每個 epoch 的 AI 回覆，以及 REQUEST、CLAIM、RETURN、CLOSE 都以 `expired lease` 拒絕。同一批事件在到期前可於回滾交易內成立 |
| 4. EXPIRE 的時間與併發 | 案例一與案例二，`apply_thread_event` | 到期前以 `expiry fence` 拒絕。到期後兩條獨立連線送出不同 `event_id`，一筆成立，另一筆以 `expiry fence` 拒絕，只新增一列租約與一筆事件 |
| 5. 停用後的內容 | 案例二，`locked_lease` | epoch 加一並轉為 `SUSPENDED`，除期限外其餘欄位與停用前相同 |
| 6. 停用後 AI 維持靜默 | 案例二，`queue_customer_reply`、`apply_thread_event` | 舊 epoch 以 `stale thread or epoch` 拒絕，新 epoch 以 `AI reply owner` 拒絕，重播 EXPIRE 以 `expiry fence` 拒絕，回覆 outbox 為零筆 |
| 7. 租戶隔離 | 兩個案例，`apply_thread_event` | 租戶 B 的 2099 年租約內容不變且仍可轉移。雙向跨租戶 EXPIRE 以 `missing lease` 拒絕，同一批租戶 A 事件在所屬租戶可成立 |
| 8. 既有斷言 | DEV-18 兩個案例與 14 步演練 | 斷言未改，結果以同版 hosted 工作為準 |
| 9. 同版檢查與獨審 | 全部變更 | 最終候選 SHA、同版 PostgreSQL 16 工作及 Antigravity2 獨審，以本卡 PR 及 handoff 為準 |

在符合前述隔離條件的 PostgreSQL 16 環境設定 `ENG02_ADMIN_DATABASE_URL` 後執行。每個新案例約需等待 30 秒，未設定時會略過，略過不算通過。

```bash
python -m pytest tests/db/full_v1_recovery/test_owner_lease_expiry_restore.py \
  tests/db/full_v1_recovery/test_owner_lease_restore.py \
  tests/db/full_v1_recovery/test_restore_rehearsal.py -v
python -m pytest -q tests/full_v1/ops tests/full_v1/conversations/test_ownership.py
python3 scripts/validate_repository.py
```

### 執行結果與限制

- 本機沒有 PostgreSQL，兩個新案例只完成收集，執行時均略過。資料庫行為須以同版 hosted `db-repository-tests` 的結果為準。
- 本機 `tests/full_v1/ops` 與 `test_ownership.py` 共 210 通過，`python3 scripts/validate_repository.py` 退出 0。
- **停用後沒有重新啟用路徑。** `SUSPENDED` 只能在到期後再次停用，或在期限內關閉，REQUEST 與 RESUME 均遭拒。沒有恢復 AI 的流程。
- 停用期限過期後的處理與操作入口由 [DEV-20](#fv1-recovery-canary-dev-20逾期停用的再停用關閉與操作入口) 補上。
- 認領證據、身分證明與渠道均為合成資料。真實渠道、現場放量及正式環境還原均未執行。

### 本卡接回位置

合併後將 merge SHA 與同版 `db-repository-tests` 工作接回母卡 `FV1-RECOVERY-CANARY` 的 `recovery_drill` 證據。母卡的三項驗收另行收證，本卡不代為完成。

## FV1-RECOVERY-CANARY-DEV-20　逾期停用的再停用、關閉與操作入口

本卡基線為 `ad96adb7473d11eb53318f9ab05046ad96d90129`。查核 `20d55580c830a55f6616b92825ba7850fe0ca8d8` 的 UCV-04、UCV-12 與 ADR 0007 至 0009，沒有禁止再次停用的條文。ADR 0009 決策 7 要求控制權變更後舊 AI 回覆失效，本卡沿用同一 epoch 規則。

- [transition_lease](../../services/conversations/ownership.py) 的 EXPIRE 分支不再排除 `SUSPENDED`。到期判斷、epoch 比對、事件去重與 `append_lease` 均沿用，`check_lease` 與 migration 未改。
- [threads.py](../../services/application/threads.py) 新增 `expire` 與 `close` 兩個 POST 動作，契約見[應用 README](../../specs/full_v1/application/README.md)。操作步驟見上方 [DEV-19](#fv1-recovery-canary-dev-19還原後遇到到期租約的攔截與停用) 的第 5 至第 9 步。

### 授權與操作界線

- 部署端的 `authorize` 會收到動作名稱 `expire` 或 `close`。只有明確回傳 `True` 才會執行，程式沒有預設授予任何人。放行名單由母卡決定。
- `close` 只接受 `SUSPENDED`。服務中的對話不能由此入口關閉，`expire` 也只處理已到期的租約。
- 沒有排程或自動停用，每次都由人員送出。同一 `Idempotency-Key` 重送會得到 409，不會重複寫入。

### 驗收與證據對照表

「還原案例」為 [test_owner_lease_expiry_restore.py](../../tests/db/full_v1_recovery/test_owner_lease_expiry_restore.py) 的 `test_expired_suspension_resuspends_once_then_closes`。「HTTP 案例」為 [test_thread_http.py](../../tests/db/full_v1_application/test_thread_http.py) 的 `test_expired_suspension_http_resuspend_and_close`。兩者都在 PostgreSQL 執行，等待資料庫時鐘越過期限。「單元案例」為 [test_ownership.py](../../tests/full_v1/conversations/test_ownership.py) 與 [test_threads.py](../../tests/full_v1/application/test_threads.py) 的新增案例。

| 驗收項 | 案例 | 核對內容 |
| --- | --- | --- |
| 1. 再次停用後可關閉 | 還原、HTTP、單元案例 | 三種原狀態的租約逾期停用後各再停用一次。epoch 加一，owner、交接 attempt 與認領證據不變，隨後關閉 |
| 2. 時間與終止狀態 | 還原、單元案例，`test_lease_expired_during_downtime_rejects_replies_and_handoffs` 末段 | 未到期為 `expiry fence`，新期限已過為 `expired lease`，逾期直接關閉為 `expired lease`，CLOSED 到期後為 `closed` |
| 3. 併發、重播與隔離 | 還原、HTTP 案例 | 兩條獨立連線同時送出，一筆成立，另一筆遭拒，只新增一列租約與一筆 `Thread.LeaseEvent`。重播、舊 epoch 與跨租戶事件遭拒，內容不變 |
| 4. AI 維持靜默 | 還原、HTTP 案例，`queue_customer_reply`、`commit_ai_reply` | 再停用前後及關閉後，各 epoch 的 AI 回覆均遭拒，`Conversation.CustomerReplyRequested` 為零筆 |
| 5. HTTP 授權與輸入 | HTTP、單元案例 | 未授權為 403 且租約與 outbox 不變。其他動作的授權不能代替。欄位、時區或鍵不符為 400，舊 epoch 為 409，`close` 對六種非停用狀態為 409 |
| 6. 操作人 | HTTP、單元案例 | `Thread.LeaseEvent` 的 actor 等於登入人員。請求帶入 `actor` 或 `tenant_id` 為 400 |
| 7. 文件 | 本手冊、[handoff.md](../../specs/full_v1/conversations/handoff.md)、應用 README | 移除無法再停用及沒有入口的說明，保留停用後不能恢復 AI 的限制 |
| 8. 修正前後與同版檢查 | 全部新增案例 | 見下方。最終候選的 SHA、CI 與 Claude2 獨審以本卡 PR 及 handoff 為準 |

```bash
python -m pytest -q tests/full_v1/conversations/test_ownership.py \
  tests/full_v1/application/test_threads.py tests/full_v1/ops
python -m pytest -v tests/db/full_v1_recovery/test_owner_lease_expiry_restore.py \
  tests/db/full_v1_application/test_thread_http.py
python3 scripts/validate_repository.py
```

第二道命令需要符合 DEV-19 隔離條件的 PostgreSQL 16 與 `ENG02_ADMIN_DATABASE_URL`，未設定時略過，略過不算通過。

### 執行結果與限制

| 版本 | 本機指定測試 | PostgreSQL 16 工作 |
| --- | --- | --- |
| 修正前：基線程式加新增測試 `3cfe480` | 15 失敗、233 通過，退出 1 | [51140702310](https://github.com/ajoe734/travel-ai-platform/actions/runs/51140702310/job/157935346661)，3 失敗、1328 通過、0 略過。再次 EXPIRE 得 `illegal lease transition`，HTTP `expire` 得 404 |
| 修正後 `bbb3da2` | 248 通過，退出 0 | [51141027368](https://github.com/ajoe734/travel-ai-platform/actions/runs/51141027368/job/157936484518)，PostgreSQL 16.16，1331 通過、0 失敗、0 略過 |

- 修正前失敗的三個資料庫案例是還原案例、HTTP 案例，以及末段改為新行為的 `test_lease_expired_during_downtime_rejects_replies_and_handoffs`。還原案例在修正後共核對 70 次拒絕，回覆為零筆。
- 新增的輸入案例中，請求帶入 `actor` 與 `tenant_id` 的 `expire` 兩例在修正前已由既有檢查拒絕，用來確認新動作沒有繞過它。
- `bbb3da2` 之後只補本手冊，程式與測試不變。
- 本機沒有執行 PostgreSQL，資料庫結果以同版 hosted `db-repository-tests` 的逐案紀錄為準。
- 登入、認領證據、身分證明與渠道均為合成資料。未部署，也未驗證正式環境的授權名單、真實渠道或現場放量。

### 本卡接回位置

合併後將 merge SHA 與同版 `db-repository-tests` 工作接回母卡 `FV1-RECOVERY-CANARY` 的 `recovery_drill` 證據。母卡的三項驗收另行收證，本卡不代為完成。
