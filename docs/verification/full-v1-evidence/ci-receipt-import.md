# FV1-ACCEPT-DEV-2：CI 原始紀錄收據匯入

- 原卡：FV1-ACCEPT（原交付與外部驗收不變）；本卡只擴充 `scripts/full_v1_evidence.py` 的離線入口。
- 基準：`941722c1`，沿用 #29 校驗器的逐列判定。正式整合收證仍由母卡執行。
- 接回位置：manifest 的列把 `receipt` 指向 `.log`／`.txt` 即走本路徑；`.json` 收據行為不變。

## 規則

1. 原始檔不改寫。報告 `raw_receipts` 附 `raw_sha256`、檢出 SHA、`run_id`、`run_attempt`、`job`、`checkout_count`。
2. 檢出版本只取 `actions/checkout` 輸出的 `git log -1 --format=%H` 之完整 40 位 SHA（去時間前綴與 ANSI 後）。
   不用短版 `HEAD is now at`、檔名或手填版本。
3. 缺少 → `missing_checkout_sha`；多個不同或格式不完整 → `ambiguous_checkout_sha`；多次但 SHA 全同才認列。
3a. 檢出只認 `##[group]Run actions/checkout` 至 `##[endgroup]` 群組內的 `git log -1 --format=%H`；群組外的一般 git log 不算。
    逐案結果只取最後一次檢出群組之後的行，先於檢出的結果不認列。
3b. 同一原始檔被多列以不同 `run_id`／`run_attempt`／`job` 綁定時，所有相關列 `conflicting_receipt_binding`，不認列；
    不同 attempt 需各自獨立的原始 log。`raw_receipts[].cases` 列出逐案 `id`／`case`。
4. 該列須帶 `run_id`、`run_attempt`（數字）、`job`，否則 `missing_*`。不同 attempt 視為不同收據。
5. 候選 SHA 與合併測試版是不同 SHA，各自以對應 SHA 審核；錯版為 `receipt_sha_mismatch`，不得認列。
6. 逐案結果、失敗／略過、重複案例（`ambiguous_result`、`duplicate_case`）沿用既有判定；60 項矩陣與 059 外部待驗限制不變。

## 退修（Codex 審查 3b7794f）逐項新舊結果

| 項目 | 舊（3b7794f） | 新 |
| --- | --- | --- |
| 1a 去掉 checkout 群組只剩一般 git log（`L[:1]+L[2:4]+L[5:]`） | 錯認 2 passed | 0 passed，`missing_checkout_sha` |
| 1b 測完才 checkout（`L[:1]+L[5:]+L[1:5]`） | 錯認 2 passed | 0 passed，`missing_log`（檢出後無結果） |
| 1c 合法格式回歸 | 2 passed | 2 passed |
| 2 同一 job.log，rows[1] 改 run_id/attempt/job | 報 2 份收據、2 passed | 0 passed、無收據、兩列 `conflicting_receipt_binding` |
| 2 attempt 正例 | 同一檔兩種綁定 | 改用獨立 a1.log／a2.log，逐案可追溯 |
| 3 樣本對應 | 兩版都填 154315247571 | 候選 SHA→154315247571，合併版→154315282301 |

## 驗證

`pytest tests/full_v1/acceptance`（語法／離線模擬）：43 通過；`python3 scripts/validate_repository.py` 通過。測試用 #50 工作 154315247571（候選 757d54da）／154315282301（合併版 fd0450e2）的檢出 SHA 與去識別化格式的合成紀錄，
**不是業務實測**；未讀取秘密、未發外部請求、未新增 CI 工作流。資料庫、真實供應商、上線驗證：未執行。外部驗收未執行。
