# FV1-BOOKING-DEV-10 體驗共同資源的寫入限制

基線為 dev `05d577c9006185de3a4bc1ef5712538b3de87e81`，包含 #162
（`151ca93`）的[回調帳號核對](webhook_account_binding.md)。原卡 FV1-BOOKING
於同版 CI 與 Antigravity2 獨審後從 `services/fulfillment/service.py` 的
`approve_consent`、`dispatch_booking` 接回，原卡候選及外部驗收不變。

## 契約

`QuoteCatalog` 仍依 `terms.shared` 查詢每份資源並保留可售報價。
`connectors/mocks/experience_reservation.py` 的 `create_booking` 只接受一個
`session_id` 及 `party_size`，讀到剩餘容量不能保證寫入時仍有名額。
批准與 NEW 首派共用 `_require_dispatchable_quote`。在來源與帳號核對後，
`_require_single_session_write` 只允許明確的空清單，其他情形拋出
`WorkPhaseMismatchError`，不逐筆寫入。不影響拒絕選項。舊 NEW 保持未送。
已送出的查核與回調仍走 `_assert_booking_binding` 和 `_require_booking_source`，
核對原批准、帳號、租戶與業務鍵，不要求新寫入能力或報價仍有效。

## 驗收證據

反例提交 `088375e650db241e06fa000f384dc9b73f824d81` 僅增加測試。
修正提交 `d2c9bee897ade7501ee0ad2d8234878a43b071e8`。下列案例均位於
`tests/full_v1/booking/test_shared_resource_dispatch.py`。使用既有
ExperienceReservationMock，儲存與 inbox 由測試替身提供。僅在建立舊批准資料時
暫時停用新增限制，呼叫 worker 前已恢復。歷史 UNKNOWN 由模擬器先按原鍵建單。

| 驗收情境 | 正式路徑與測試 | 基線 → 修正版 |
| --- | --- | --- |
| 共用一件裝備 | test_single_session_writer、test_previously_approved_quotes，兩場各一人 | 單獨呼叫寫入器兩次都成功，主場次各占一份，裝備占零份。修正後仍以此確認寫入器限制 |
| 批准及首次派送 | test_both_quotes_stay_pending、test_previously_approved_quotes，後者使用建單後故障注入點 | 舊批准未拒絕、兩場建立次數各 1 → 兩份決策維持 PENDING，舊批准在 claim 及 attempt 前拒派，各建立 0 次 |
| 一般場次及重播 | test_single_session_completes_once | 新增回歸，DONE、COMPLETED、一次證據，重播未再建立 |
| 歷史 UNKNOWN | test_historical_unknown_requires_original_account，reconcile_booking、process_booking_webhook | 新增兩例，過期後原帳號依原鍵查核或接收確認均 DONE，錯帳號在讀取或收件前拒絕，沒有重送 |
| 同版 CI 及獨審 | 以 handoff 的 PR head 對照 hosted checks 及 Antigravity2 結論 | 交接時待驗，請核對兩個寫入入口均無僅憑類型與帳號放行的路徑 |

- 反例執行 `python -m pytest -q tests/full_v1/booking/test_shared_resource_dispatch.py --tb=short`，退出 1，1 過、2 敗。修正後同範圍 6 過。
- 修正後 `python -m pytest -q tests/full_v1/booking tests/full_v1/ops/test_recovery_quote_contract.py --tb=short`，退出 0，167 過，7 項既有 RefResolver 棄用警告，無跳過。
- `python3 scripts/validate_repository.py` 退出 0。上述 pytest 使用 `/tmp/fvenv/bin/python`。
- 本機未啟動 PostgreSQL 或產品服務。資料庫驗證待 hosted CI，正式供應商原子占用能力、交易整合與上線仍由原卡驗收。
