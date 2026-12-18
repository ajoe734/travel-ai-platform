# FV1-BOOKING-DEV-8 重啟查核的帳號綁定

從 dev `2519d4e7fcbbd255ce839b14c6a5273a75344c65` 接續 [#153 的操作隔離](operation_isolation.md)。
原卡 FV1-BOOKING 由 `services/fulfillment/service.py` 的
`FulfillmentService.reconcile_booking` 接回，原卡候選與外部驗收保持原狀。

## 查核契約

- `0002_work_execution.up.sql` 的租戶、任務 ID 與 business key 可定位訂位，但不同帳號可以各自持有同一 key。
  `0003_decision_approval_authorization.up.sql` 的 `approval_record` 依租戶隔離且不可變。
  `_assert_booking_binding` 從任務的 approval_id 取得該原件，核對主體、案件、決策、Work、
  操作與完成條件。由 `_booking_snapshot` 重建批准標的，核對 manifest、確認標的雜湊、
  原請求雜湊及快照內容。只改快照並重算其雜湊仍無法換帳號。
- 首次派送和查核共用 `_require_booking_source`。原批准的 experience 庫存來源、帳號參照和
  連接器必須同租戶，連接器帳號須等於庫存來源的帳號 UUID。查核在取租約前拒絕不符資料，
  拋出 `WorkPhaseMismatchError`。取租約後，`_require_same_booking` 比對
  `execution_repository.acquire_lease` 的實際回傳列與先前驗證的任務，再核對快照帳號。
  不符時回滾，未記錄 RECONCILE，也不呼叫供應商。
- 新派送仍需有效批准與可用報價。已送訂位只讀取歷史批准，無須載入新目錄。
  終態訂位沿用 `ALREADY_TERMINAL_NO_OP`。未改動回調、通知或重試規則。
  `scripts/full_v1_recovery.py` 的首次重啟及還原重播都使用
  `_make_recording_booking_mock` 綁定的原租戶與 `BOOKING_SOURCE_ACCOUNT`，呼叫介面不變。

## 重現與回歸

使用 Repository validation 的 PostgreSQL 16、正式 migration、app_role 和
`tests/db/full_v1_booking/test_reconciliation_account_binding.py`。
帳號 A 派送後模擬逾時，另在 B 的獨立 ExperienceReservationMock 建立相同 key 的合成回覆。
兩個帳號的外部編號不同。每次重啟建立新服務，工作交易另開連線。

| 驗收情境 | 基線與修正結果 |
| --- | --- |
| 同租戶 B、跨租戶或無帳號 | 基線 `test_restart` 查 B 一次，訂單寫入 B 編號，狀態／租約序號／嘗試筆數從 UNKNOWN／1／1 變成 DONE／2／2。修正版三種待查狀態均在取租約前拒絕，零查詢、零建立，逐列比對任務、嘗試、觀察、Work、訂單、升級與證據不變。 |
| 來源缺失、快照替換、manifest 不符、取租約時變更 | `test_damaged_source` 以合成資料改寫快照並重算雜湊。替換時連接器也改成新帳號。租約案例在同一交易注入變更，仍執行正式 UPDATE RETURNING，拒絕後保留原狀。此為故障注入，未模擬兩個程序競速。 |
| 原帳號與過期報價 | `test_restart` 覆蓋逾時 UNKNOWN、外部成功後中斷 EXECUTING，以及透過正式 repository 設為 WAITING 的情境。於報價到期一分鐘後換回 A，僅以原鍵查一次。訂單及證據均指向 A，只有 DISPATCH、RECONCILE 各一筆，終態重播無變動。 |
| 訂位與復原 | 執行全套 DB 回歸，含既有派送、操作隔離、語音續接及隔離備份還原演練。 |

[基線 f8544684200bf7288d94baba3fe3473c4e71c8b6](https://github.com/ajoe734/travel-ai-platform/actions/runs/50158751777/job/154675643077)
只加 UNKNOWN 反例。`pytest tests/db -v` 退出 1，465 過、1 敗、0 略過、9 警告。
失敗輸出含 `used B True`。其餘情境於修正版擴充，未在基線另跑。

[修正版 85c708a2588ee2ca0734b3cc52c0405cb8260881](https://github.com/ajoe734/travel-ai-platform/actions/runs/50159251225/job/154677395522)
執行相同命令退出 0，472 過、0 敗、0 略過、9 警告。包含上表新增 7 例和
`test_fulfillment_workflow.py` 19 例。還原演練記錄訂位備份前寫一次，重啟後讀一次、寫零次，
兩次重播均零讀寫。同輪 migration 成功，`python3 -m pytest tests --ignore=tests/db -v`
退出 0，1520 過、0 略過、307 警告。本機使用既有虛擬環境執行
`python -m pytest tests/full_v1/booking tests/full_v1/ops/test_recovery_quote_contract.py -q`
退出 0，161 過、0 略過、7 警告。異動 Python 檔的 `python3 -m py_compile`、
`git diff --check` 和 `python3 scripts/validate_repository.py` 均退出 0。

本機未啟動資料庫。外部訂位與查詢僅使用合成連接器，未接觸真實交易、部署或執行原卡外部驗收。
後續提交只補此文件，最終候選以 PR head、[同分支驗證](https://github.com/ajoe734/travel-ai-platform/actions/workflows/repository-validation.yml?branch=codex%2Ffv1-booking-dev-8)
與 Antigravity2 同版獨審為準。
