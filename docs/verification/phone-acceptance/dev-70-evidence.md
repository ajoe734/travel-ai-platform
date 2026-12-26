# `VOICE-E2E-TRAVEL-01-DEV-70` 交付與驗證紀錄（§0.7）

- **任務**：補齊手機實測的隔離測試入口：同源工作台（缺口 1）與測試用合成登入注入（缺口 2，正式模式嚴格拒絕）
- **基線（Base SHA）**：`2926671d`（`origin/dev`）
- **分支**：`antigravity/voice-e2e-travel-01-dev-70`
- **Owner / Reviewer**：`Antigravity` / `Claude2`

> [!IMPORTANT]
> **實機證據界線**：本任務**沒有**啟動對外網路、沒有開啟隧道、沒有安裝連線服務、沒有使用付費資源或真實資料，也**沒有**登錄任何實體手機實測證據。本任務新增的 Playwright 測試（`PHONE-ENTRY`、`TOUCH-PHONE`）均屬瀏覽器引擎模擬，不得填入 `device_test` 或 `PHYSICAL_DEVICE_SOURCES`。

## §0.7 驗收對照表

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| **缺口 1**：一個指令可啟動並關閉隔離測試環境且只綁 `127.0.0.1` | `scripts/run_full_v1.py`（`offline_loopback_only`、`phone_acceptance_configuration`、`_phone_acceptance_main`、`start`/`status`/`reset`/`pbx`/`stop`）；`services/application/__main__.py`（`SameOriginWorkbenchWSGI`、`create_same_origin_workbench_wsgi`、`PhoneAcceptanceHarness`） | 基線 `2926671d` 執行 `python3 -S scripts/run_full_v1.py phone-acceptance start --port 8090` 退出 `2`（`僅接受 serve 或 tick`）；`test_phone_acceptance_cli.py` **32 failed**（exit `1`）→ 修正後 `test_phone_acceptance_cli.py`＋`test_dev_startup.py` **43 passed**（exit `0`） | 本機：`python3 -m pytest tests/full_v1/application/test_phone_acceptance_cli.py tests/full_v1/integration/test_dev_startup.py -v`（exit `0`，43 passed）；hosted CI：`workbench-browser.yml` `PHONE-ENTRY` / `TOUCH-PHONE`（pending） | 本 VM 禁止啟動 PG／產品伺服器／Playwright；真實固定埠啟動、關閉與 `healthz` 拒絕由 hosted `workbench-api-browser` 實跑 |
| **缺口 2**：手機包的登入與操作步驟可走完並附修正前失敗與修正後通過的測試 | `services/application/__main__.py`（`SameOriginWorkbenchWSGI.__call__`）；`tests/full_v1/application/test_phone_acceptance_wsgi.py`；`tests/full_v1_browser/api.spec.mjs`（`PHONE-ENTRY` 覆蓋 `--no-synthetic-login` 重現 401「登入逾時」與 `B01–B41` 純鍵盤流程；`TOUCH-PHONE` 覆蓋 `A01–A39` 觸控流程）；`.github/workflows/workbench-browser.yml` | 基線無同源入口且未注入時必回 `401`（「登入逾時」）；修正後 `--no-synthetic-login` 仍回 `401`，啟用測試注入則走完鍵盤與觸控流程 | 本機：`node --check tests/full_v1_browser/api.spec.mjs`、`py_compile`；hosted CI：`repository-validation.yml`（`test_phone_acceptance_wsgi.py`）與 `workbench-browser.yml`（`PHONE-ENTRY`、`TOUCH-PHONE`）（pending） | 本 VM 無 `psycopg` 與 Playwright；完整 WSGI 測試、PG 16 與三瀏覽器實跑結果待 hosted CI 寫回同候選 |
| **正式模式拒絕合成登入注入並有測試** | `services/application/__main__.py`（`PRODUCTION_ENV_KEYS`、`require_non_production_environment`、`create_same_origin_workbench_wsgi`）；`scripts/run_full_v1.py`（`_reject_production_env`、`phone_acceptance_configuration`） | 基線無此保護；修正後 CLI 拒絕 `ENVIRONMENT=production`、`APP_ENV=prod`、`TRAVEL_ENV=PRODUCTION`、`FV1_ENVIRONMENT=production`、`NODE_ENV=production`、`FV1_MODE=production`、`APP_ENV=staging`、`FV1_PROVIDER_MODE=live` 與非 `127.0.0.1` 綁定；WSGI 另拒絕 `services.application.threads.create_application` 正式組裝、`environment != "MOCK"`、`allow_synthetic_login=False` 與無效／撤銷 token | 本機：`test_phone_acceptance_cli.py` 全數通過（exit `0`）；hosted CI：`test_phone_acceptance_wsgi.py` 與 `PHONE-ENTRY`（pending） | `test_phone_acceptance_wsgi.py` 待 hosted `repository-validation.yml` 實跑 |
| **資料可重置且租約涵蓋整段實測** | `services/application/__main__.py`（`PhoneAcceptanceHarness.provision_thread`、`reset`、`deliver_pbx`、`lease_hours` 預設 4 小時）；`scripts/run_full_v1.py`（`reset`、`pbx`、`stop --drop-db`） | 修正前無重置與長期租約 CLI；修正後每次 `start`／`reset` 皆建立兩筆獨立 Thread（`thread_mobile_id`、`thread_keyboard_id`），租約與 `session_grant`、`opt_in` 期限皆為執行當下起算 `lease_hours`（預設 4 小時） | 本機：`test_phone_acceptance_cli.py` 驗證 `lease_hours` 邊界與 `pbx` 狀態驗證（exit `0`）；hosted CI：`PHONE-ENTRY` 驗證 `reset` 後產生全新 Thread ID 與 >3h 期限、`HUMAN_QUEUED epoch 3`（pending） | PG 實跑待 hosted `workbench-api-browser` |
| **手機包兩項前置缺口更新且沒有登錄實機證據** | `docs/verification/phone-acceptance/README.md`、`docs/verification/phone-acceptance/isolated-connection-options.md`、`docs/verification/phone-acceptance/dev-70-evidence.md` | 更新兩項缺口勾選狀態、指令用法、安全邊界與證據界線；第三部分 3.1／3.3 維持未填寫實機證據 | 本機：`python3 scripts/validate_repository.py`、`python3 scripts/check_secret_hygiene.py`（見下方結果） | 實機手機操作與連線方案核准須由人員另行決定與執行 |
| **同候選完成 CI 及獨立審查** | PR 對應本分支 HEAD 並交 `Claude2` 獨立審查 | — | 交接時記錄完整 `CANDIDATE_SHA` 與 PR URL；hosted CI（`Repository validation`、`Workbench browser`）與 `Claude2` 審查結果待收錄 | 未合併、未宣稱 `done` |

## 本機驗證摘要（提交前）

- Pre-fix baseline（`2926671d`）：
  - `python3 -S scripts/run_full_v1.py phone-acceptance start --port 8090` → exit `2`，stderr：`僅接受 serve 或 tick，請參閱 docs/operations/full-v1-dev.md`
  - `python3 -m pytest tests/full_v1/application/test_phone_acceptance_cli.py -v` → exit `1`，`32 failed in 1.09s`
- Post-fix local checks（全部 exit `0`）：
  - `python3 -m pytest tests/full_v1/application/test_phone_acceptance_cli.py tests/full_v1/integration/test_dev_startup.py -v` → exit `0`，`43 passed in 2.82s`
  - `python3 -m py_compile scripts/run_full_v1.py services/application/__main__.py tests/full_v1/application/test_phone_acceptance_cli.py tests/full_v1/application/test_phone_acceptance_wsgi.py` → exit `0`（`py_compile passed`）
  - `node --check tests/full_v1_browser/api.spec.mjs` → exit `0`（`node --check passed`）
  - `python3 scripts/validate_repository.py` → exit `0`（`Repository checks: passed`，12 原始檔、1518 本地連結、5 JS 腳本）
  - `python3 scripts/check_secret_hygiene.py` → exit `0`（`secret hygiene passed`）
- 未於本 VM 執行（依環境限制交由 hosted CI）：
  - `tests/full_v1/application/test_phone_acceptance_wsgi.py`（本機無 `psycopg`）
  - `tests/db/**`（本機無隔離 PostgreSQL 16）
  - `tests/full_v1_browser/api.spec.mjs`（本機禁止啟動瀏覽器／Playwright／產品伺服器）
  - 實體手機與實體鍵盤實測（須人員另行授權與執行）
