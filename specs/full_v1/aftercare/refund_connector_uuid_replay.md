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

## 驗收證據（待本候選實跑補齊）

| 驗收項 | 正式路徑與測試 | 結果／限制 |
| --- | --- | --- |
| 大寫及無連字號同 connector 重播 | `submit_refund_to_original_collector`；`test_original_route_connector_uuid_alias_replays_original_submission` | 待隔離 PostgreSQL 實跑 |
| 不同 connector、收款帳號、環境不變動 | 同入口；`test_original_route_replay_mismatch_does_not_mutate_refund_or_balance` | 待隔離 PostgreSQL 實跑 |
| 跨 tenant 與獨立連線等價重播 | 同入口；`test_concurrent_alias_replays_and_cross_tenant_request_keep_one_submission` | 待隔離 PostgreSQL 實跑 |
| `PENDING`／`UNKNOWN` 不重送或釋放 | `mark_refund_awaiting_reconciliation` 與 `test_pending_or_unknown_alias_replay_never_resubmits_or_releases_reservation` | 待隔離 PostgreSQL 實跑 |

完成後，將以同一 candidate SHA 補記實際命令、版本、退出碼及未驗的真實供應商範圍，交
`Antigravity` 依 AI Collaboration Guide §0.7 逐項審查；合併後由 `FV1-AFTERCARE` 接回。
