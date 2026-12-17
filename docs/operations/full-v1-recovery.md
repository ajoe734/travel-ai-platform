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

演練共 12 個有序步驟，每個步驟皆記錄實際耗時（`elapsed_ms`）與 `passed`／`failed`／`skipped` 計數：

1. **遷移與雙租戶合成寫入（`migrate_source`、`seed_synthetic_operations`）**：
   - 於來源庫執行 [db/migrate.py](../../db/migrate.py) 全部 `0001`–`0014` 遷移。
   - 建立兩個 `environment='TEST'` 的合成租戶（`tenant_a`、`tenant_b`），確認庫內無任何 `PRODUCTION` 租戶。
   - `tenant_a` 透過正式入口建立四項本地狀態為 `UNKNOWN` 的操作（訂位 `booking.create`、退款 `refund`、發布 `publication.update`、通知 `notification.send`），並同時建立兩項外部審核中（`PENDING`）的獨立操作（退款 `rehearsal:refund:pending`、渠道發布 `ota-review`）。
   - `tenant_b` 建立對照資料，並刻意重用相同退款 `business_key`（`rehearsal:refund:unknown`）驗證跨租戶隔離。
2. **實際備份與還原核對（`snapshot_source`、`pg_dump_backup`、`pg_restore_target`、`verify_restore_counts_and_keys`）**：
   - 以 `app_role` + `read_only=True` 擷取來源 19 張表各租戶筆數與原 `business_key`／ID／狀態快照並關閉來源連線。
   - 使用 `pg_dump --format=custom --no-owner` 備份，再以 `pg_restore --exit-on-error --single-transaction --no-owner` 還原至全新目標庫。
   - 核對 `schema_migrations`、各租戶全部資料表筆數及原 `business_key` 與來源快照 100% 一致。
3. **還原後唯讀影響查詢（`verify_rls_and_affected_operations`）**：
   - 沿用 `#32` 的 [ops_repository.affected_operations](../../db/repository/ops_repository.py) 與 `operational_alerts`（`app_role` + `read_only=True` + `tenant_transaction`），確認可正確區分 `UNKNOWN` 與 `PENDING`，且雙租戶互相不可見。
4. **程序重啟後先唯讀查核與兩次重播反例（`restart_reconcile_first_check`、`restart_replay_1`、`restart_replay_2`、`verify_invariants_and_tenant_b`）**：
   - 僅連線目標庫並建立全新 [FulfillmentService](../../services/fulfillment/service.py) 與 [PublicationService](../../services/publication/service.py) 實例。
   - 先驗證四類操作的防重送保護（`dispatch_booking`、`claim_new_task_for_dispatch`、`submit_refund_to_original_collector`、`release_refund_reservation`、`retry_failed_publication`、`send_notification` 均不得重送或誤釋放）。
   - 對四項 `UNKNOWN` 先執行唯讀查核（`READ` lookup）：訂位轉 `DONE`/`COMPLETED`、退款轉 `SUCCEEDED`（付款餘額更新為 `captured=1000, refunded=300, reserved=200`）、渠道發布轉 `LIVE`、通知轉 `DONE`；同時兩項外部審核中（`PENDING` 退款與 `PENDING` 發布）維持獨立 `PENDING` 狀態。
   - 連續執行兩次重播反例（`replay_1`、`replay_2`），驗證重啟與兩次重播期間外部 `WRITE` 呼叫次數皆為 `0`，每項操作的外部寫入總數維持 `1`，且 `tenant_b` 資料全程不變、來源庫維持原 `UNKNOWN` 狀態。

### 跨程序與失敗紀錄

來源程序由 `spawn` 啟動，完成遷移、合成寫入及快照後結束。主程序等候來源程序退出，再執行備份、還原和查核。兩者只交換演練資料、識別碼、快照和模擬供應商帳本，服務實例、連線與鎖不沿用。報告以 `processes.source` 和 `processes.reconciliation` 記錄兩個 PID。此範圍未涵蓋作業系統重開機或正式應用部署。

成功時 stdout 輸出 JSON。步驟內發生例外時 stderr 先列出 JSON 統計，再列出錯誤，程序以非零碼結束。失敗後未執行的步驟計為 `skipped`，耗時為零。`total_elapsed_ms` 是各步驟實測時間總和，不含程序啟動時間。連線前的設定拒絕只輸出錯誤。Hosted CI 在 `db-repository-tests` 的完整演練案例旁保留各步驟耗時、計數及 PID，不輸出密碼或業務內容。

### 資料庫實測與供應商模擬區分

| 類別 | 涵蓋元件 | 證明範圍 | 不得因此宣稱 |
|---|---|---|---|
| **資料庫實測（`database`）** | `db/migrate.py`（0001–0014）、`pg_dump`/`pg_restore`、`app_role` RLS、`ops_repository`、正式 repository 與 `FulfillmentService`/`PublicationService` 交易／租約／狀態機 | 隔離備份還原、租戶隔離、原 `business_key` 保留、重啟防重送與狀態收斂之持久化行為 | 正式環境叢集效能或人工維運演練已完成 |
| **供應商模擬（`provider_mock`）** | `ExperienceReservationMock`、`OtaDelayedPublicationMock`、`SyntheticRefundCollectorMock`、`SyntheticNotificationMock` | 模擬外部逾時／審核中時本地重啟會先查核且不重複發起模擬寫入 | 真實訂位系統、金流、OTA 或簡訊閘道授權與行為已接通 |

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
