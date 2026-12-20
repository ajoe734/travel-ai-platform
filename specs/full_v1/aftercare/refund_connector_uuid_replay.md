# FV1-AFTERCARE-DEV-9 原退款路徑連接帳號 UUID 重播 v1

2026-12-20。本卡延續 `FV1-AFTERCARE-DEV-7`（退款保留 UUID 重播）及
`FV1-AFTERCARE-DEV-8`（Credit UUID 重播）的 PostgreSQL UUID 身分判定；母卡
`FV1-AFTERCARE` 的外部驗收、候選與接回責任不變。本卡只以隔離合成資料驗證
`refund_repository.submit_refund_to_original_collector`，不呼叫 PSP、真實金流或渠道。

## 修改邊界

- `refund.connector_account_id` 是 PostgreSQL `uuid`。首次提交寫入後，資料庫會以
  canonical `uuid::text` 表示保存；原本 `str(submitted_connector) == str(connector_account_id)`
  卻將已正規化的資料庫值與呼叫端原始字串比較，導致同一個含英文字母的 UUID 若以
  大寫或無連字號重播而誤拋 `RefundRouteMismatch`。
- 正式既有提交入口現在先以 `SELECT %s::uuid::text` 正規化請求的
  `connector_account_id`，並讓已提交列以 `connector_account_id::text` 取回後直接比較。
  沒有新入口，也沒有修改外部 I/O 邊界。
- 保留 tenant、refund、收款帳號、environment、付款幣別／精度及狀態限制；不同
  connector／收款帳號／環境仍是 `RefundRouteMismatch`。`PENDING`、`UNKNOWN` 仍不能
  重送或釋放保留額。

## 隔離 PostgreSQL 驗收證據

本機以 PostgreSQL 16.2 私有 Unix socket、正式 migration、`app_role` 測試連線、
Python 3.12.3、psycopg 3.2.3 與 pytest 8.3.4 執行。資料均由測試 fixture 建立；沒有
Mock 掉 repository SQL、RLS、列鎖或 UUID 轉換，亦未連接真實收款方。

| Finding／驗收項 | 正式路徑與測試 | 修正前 → 修正版 | 命令與結果／限制 |
| --- | --- | --- |
| 含英文字母的 connector UUID 以大寫／無連字號重播誤拋 `RefundRouteMismatch` | `submit_refund_to_original_collector`；`test_original_route_connector_uuid_alias_replays_original_submission` | 基線 `fe9ece1`：兩種別名各誤拋一次 `RefundRouteMismatch`；修正版：均回傳原提交結果，退款仍唯一且付款保留額為 `(100, 0, 30)` | 基線 detached worktree：`pytest -q tests/db/full_v1_aftercare/test_refund_connector_uuid_replay.py`，exit 1（`3 failed, 5 passed`；其中 2 項正向別名失敗，另 1 項是同一缺陷的雙連線別名重播）；修正版同檔 exit 0（`8 passed`） |
| 不同 connector、收款帳號、環境不變動 | 同入口；`test_original_route_replay_mismatch_does_not_mutate_refund_or_balance` | 修正版 3 項均拒絕，提交列和付款快照不變 | 修正版同檔 `8 passed`，exit 0 |
| 跨 tenant 與獨立連線並發等價重播 | 同入口；`test_concurrent_alias_replays_and_cross_tenant_request_keep_one_submission` | 修正版以 `pg_blocking_pids` 證明第二條 app-role 連線等待首筆提交 commit，再以大寫無連字號 UUID 重播；跨 tenant 看不到該退款且另一付款保留額仍為 0 | 修正版同檔 `8 passed`，exit 0 |
| `PENDING`／`UNKNOWN` 不重送或釋放 | `mark_refund_awaiting_reconciliation` 與 `test_pending_or_unknown_alias_replay_never_resubmits_or_releases_reservation` | 修正版兩種狀態都拒絕提交重播且維持 `(100, 0, 30)` | 修正版同檔 `8 passed`，exit 0 |
| 原退款保留、精度、查核並發回歸 | 既有 `test_refund_reconciliation_concurrency.py`、`test_refund_payment_scale.py`、`test_refund_concurrency.py`、`test_credit_remedy.py` 與完整 `tests/db/full_v1_aftercare` | 修正版維持既有結果 | 四檔 `pytest -q` exit 0（`23 passed`）；完整 aftercare `pytest -q tests/db/full_v1_aftercare` exit 0（`87 passed`） |
| 語法與 repository validation | 三個本卡檔案及全倉靜態檢查 | 通過 | `python3 -m py_compile ...`、`python3 scripts/validate_repository.py`、`git diff --check`，均 exit 0；repository validation 驗證 12 個原始檔、843 個文件連結及 5 個 JS，非 production／供應商驗收 |

尚未驗證真實 PSP／渠道，也未執行退款；這些外部範圍及 hosted CI 仍由 candidate
lifecycle 與母卡 `FV1-AFTERCARE` 接回。交 `Antigravity` 時須以同一 candidate SHA
依 AI Collaboration Guide §0.7 逐項審查。
