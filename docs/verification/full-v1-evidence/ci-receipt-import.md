# FV1-ACCEPT-DEV-2：CI 原始紀錄收據匯入

- 原卡：FV1-ACCEPT（原交付與外部驗收不變）；本卡只擴充 `scripts/full_v1_evidence.py` 的離線入口。
- 基準：`941722c1`，沿用 #29 校驗器的逐列判定。正式整合收證仍由母卡執行。
- 接回位置：manifest 的列把 `receipt` 指向 `.log`／`.txt` 即走本路徑；`.json` 收據行為不變。

## 規則

1. 原始檔不改寫。報告 `raw_receipts` 附 `raw_sha256`、檢出 SHA、`run_id`、`run_attempt`、`job`、`checkout_count`。
2. 檢出版本只取 `actions/checkout` 輸出的 `git log -1 --format=%H` 之完整 40 位 SHA（去時間前綴與 ANSI 後）。
   不用短版 `HEAD is now at`、檔名或手填版本。
3. 缺少 → `missing_checkout_sha`；多個不同或格式不完整 → `ambiguous_checkout_sha`；多次但 SHA 全同才認列。
3a. （統一規則，取代舊 3a／3a'）檢出步驟自 `##[group]Run actions/checkout@<ref>`（action 名須精確為 `actions/checkout`，
    `actions/checkout-helper@` 等不算）起，到下一個 `##[group]Run ` 步驟或檔尾；`Checking out the ref` 等子群組先結束、
    其後才輸出 `git log -1 --format=%H` 的 #50 去識別化格式亦屬同一步驟。逐次判定：步驟內每個 git log 命令須緊接完整 40 位 SHA；
    步驟內無命令或輸出不完整即無法核實，整份拒絕（`ambiguous_checkout_sha`）；同版多次全部核實才認列、異版拒絕。步驟外的一般 git log 不算。
    逐案結果取自**首次有效檢出之後**的全部行，保留其後各同版區段的失敗／略過／重複；首次檢出前的結果不認列。
3b. 同一原始檔被多列以不同 `run_id`／`run_attempt`／`job` 綁定時，所有相關列 `conflicting_receipt_binding`，不認列；
    不同 attempt 需各自獨立的原始 log。`raw_receipts[].cases` 列出逐案 `id`／`case`。
4. 該列須帶非空字串 `run_id`、`job` 及正整數 `run_attempt`（int 或十進位字串；0、00、負數、bool、小數皆拒絕為 `missing_run_attempt`），預掃與逐列檢查共用同一正規化。不同 attempt 視為不同收據。
5. 候選 SHA 與合併測試版是不同 SHA，各自以對應 SHA 審核；錯版為 `receipt_sha_mismatch`，不得認列。
6. 逐案結果、失敗／略過、重複案例（`ambiguous_result`、`duplicate_case`）沿用既有判定；60 項矩陣與 059 外部待驗限制不變。

## 退修（Codex 審查 3b7794f）逐項新舊結果

| 項目 | 舊（3b7794f） | 新 |
| --- | --- | --- |
| 1a 去掉 checkout 群組只剩一般 git log（`L[:1]+L[2:4]+L[5:]`） | 錯認 2 passed | 0 passed，`missing_checkout_sha` |
| 1b 測完才 checkout（`L[:1]+L[5:]+L[1:5]`） | 錯認 2 passed | 0 passed，`missing_result`（檢出後無結果；第三輪起檢出步驟含 endgroup，不再是 missing_log） |
| 1c 合法格式回歸 | 2 passed | 2 passed |
| 2 同一 job.log，rows[1] 改 run_id/attempt/job | 報 2 份收據、2 passed | 0 passed、無收據、兩列 `conflicting_receipt_binding` |
| 2 attempt 正例 | 同一檔兩種綁定 | 改用獨立 a1.log／a2.log，逐案可追溯 |
| 3 樣本對應 | 兩版都填 154315247571 | 候選 SHA→154315247571，合併版→154315282301 |

## 退修（Codex 審查 dd9d14c）逐項新舊結果

| 項目 | 舊（dd9d14c） | 新 |
| --- | --- | --- |
| 無 git log 命令的第二次 checkout 群組（`L[:5]+[L[1],'HEAD is now at fd0450e Merge',L[4]]+L[5:]`） | 2 passed、checkout_count=1 | 0 passed，`ambiguous_checkout_sha` |
| 未閉合的第二次 checkout（`L[:5]+[L[1]]+L[5:]`） | 2 passed、checkout_count=1 | 0 passed，`ambiguous_checkout_sha` |
| 第二次 checkout 命令後輸出不完整 SHA | 未測 | 0 passed，`ambiguous_checkout_sha` |
| 同版兩次完整 checkout | 2 passed | 2 passed、checkout_count=2 |
| #50 格式：輸入群組先 endgroup，`Checking out the ref` 結束後才輸出 git log %H | `missing_checkout_sha` | 2 passed；同格式去掉 checkout 步驟仍 `missing_checkout_sha` |
| 測試 rows_for:50 綁定 | JOBS[sha] 當 run_id、job 固定 acceptance | job＝#50 job ID（154315247571／154315282301），run_id 用獨立去識別化值 |

## 退修（Codex 審查 a573a7a）逐項新舊結果

| 項目 | 舊（a573a7a） | 新 |
| --- | --- | --- |
| ① 同版兩次檢出間含 FAILED／SKIPPED（`log_text(s,('FAILED','SKIPPED')).splitlines()+L[1:]`） | 2 passed（只取最後 SHA 後） | 0 passed，`ambiguous_result` |
| ② `actions/checkout@` 改 `actions/checkout-helper@` | 仍認列 2 passed | 0 passed，`missing_checkout_sha`；#50 正例仍 2 passed |
| ③ 第二列 `run_attempt=0,job='different'` | 被掛到第一案 attempt 1／job 154315247571，2 passed | 該列 `missing_run_attempt`，只 1 passed；測 0、"0"、"00"、True、-1、1.0 |
| ③ 有效矛盾綁定（attempt 2／job different）與列順序互換 | 拒絕 | 兩案皆 `conflicting_receipt_binding`，順序互換結果相同 |

## 退修（Codex 審查 5694d60）逐項新舊結果

| 項目 | 舊（5694d60） | 新 |
| --- | --- | --- |
| ① JSON 收據內含 `raw_sha256:"x"`（`rows_for(s,'run.json',False)`） | 2 passed，但 `raw_receipts` 列入 run.json 與 60 列 | 維持 2 passed、`raw_receipts=[]`；來源改依實際讀取分支（`read_receipt` 回傳 `is_raw`，只有 `.log`／`.txt` 經 `read_raw_receipt` 者輸出） |
| ② `/usr/bin/git log` 換成 `/usr/bin/echo git log`（及 `echo git log`） | 錯認 2 passed | 0 passed、無 `raw_receipts`；命令須為 `[command]` 後直接接 git 執行檔路徑 |
| ② `actions/checkout@v4` 換成 `actions/checkout@`（缺 ref） | 錯認 2 passed | 0 passed、無 `raw_receipts`；ref 須非空 |
| 正常 #50 格式、同版多次、異版拒絕 | 2 passed／拒絕 | 不變 |

## 驗證

`pytest tests/full_v1/acceptance`（語法／離線模擬）：58 通過；`python3 scripts/validate_repository.py` 通過。測試用 #50 工作 154315247571（候選 757d54da）／154315282301（合併版 fd0450e2）的檢出 SHA 與去識別化格式的合成紀錄，
**不是業務實測**；未讀取秘密、未發外部請求、未新增 CI 工作流。資料庫、真實供應商、上線驗證：未執行。外部驗收未執行。

## 退修（Codex 審查 f33fee8）逐項新舊結果

| 項目 | 舊（f33fee8） | 新 |
| --- | --- | --- |
| 第二次檢出（異版 MERGE）標頭改 `actions/checkout@`、`actions/checkout`、`Actions/Checkout@v4` 等缺 ref 或大小寫變體 | 標頭不符被跳過，沿用第一次 SHA，錯認 2 passed、checkout_count=1 | 0 passed、無 `raw_receipts`，`ambiguous_checkout_sha`；action 名比對不分大小寫但須完整等於 `actions/checkout`（`-helper` 仍排除），ref 缺漏的步驟記為無法核實（None），不沿用前版 |
| 同版多次、helper 排除、#50 正反例 | 通過 | 不變 |

驗證：`pytest tests/full_v1/acceptance`、`validate_repository.py` 結果：64 passed、validate 與 diff --check exit 0（語法／離線模擬；資料庫、供應商、上線、外部驗收未執行）。
