# FV1-ACCEPT-DEV-16 檢出步驟中的版本查詢

母卡 FV1-ACCEPT 合併後沿用 [CI 原始收據入口](ci-receipt-import.md)。清單的
`receipt` 指向 .log 或 .txt 時，`scripts/full_v1_evidence.py` 的
`parse_ci_log` 在原有 action 範圍內逐行呼叫 `checkout_query`。JSON 路徑未改。

基線為 #207 `c33af07650ec2fdba770e673f99b9b5986aae616`，修正與測試為
`f122b6f1138fdea478c003bb2bcaf8bd3578fa94`。基線已用
空白匹配規則 `git\s+log`，雙空格與 Tab 均未重現漏判。實際漏判出在 git 與 log 之間有選項。

只接受原格式 `log -1 --format=%H` 或 `log -1 --format='%H'`，另允許一次
`-C .`，因為它保持目前目錄。其他目錄、設定、全域選項或未知 log 參數即使
輸出同版也無法核實。僅用 shlex 分辨選項值與子命令，不執行日誌內容。

## 重現與核對

在同一 actions/checkout@v4 步驟的標準查詢與候選 A 輸出之前或之後，插入
`[command]/usr/bin/git -C . log -1 --format=%H` 和另一版 B、A 或無輸出。
A、B 沿用 test_ci_receipt_import.py 的 CANDIDATE、MERGE。新測試透過
`check_mixed` 和 `check_receipt` 比對正式 CLI JSON 與 audit 全報告。
合成日誌只有兩案，CLI 均退出 1，以下依逐列結果判讀。

| 驗收項與位置 | 基線 → 修正 | 檢查 |
| --- | --- | --- |
| test_checkout_query 異版或缺輸出，兩種順序 | -C . 原誤認兩列 → 兩列均 ambiguous_checkout_sha，無 raw_receipts | A |
| 同版與原始摘要 | -C . 原僅計一次 → 兩列通過、計兩次，raw_sha256 符合未變動位元組 | A |
| 雙空格、Tab、標準格式 | 兩版均同版計兩次，異版或缺輸出拒絕 | A |
| test_unsupported_query | 六種未支援形式原沿用前一筆 → 全拒絕 | A |
| test_command_scope、action 邊界與獨立 JSON 收據 | 步驟外命令及非 log 子命令維持計一次，既有隔離回歸通過 | A、B |
| 同版 CI、獨審與合併 | 待候選流程記錄 GitHub CI、Antigravity2 結論及合併版本 | 本機無法替代 |

使用 pytest 9.2.0。基線僅加入同一份新測試，修正版未跳過測試。

- A `python3 -m pytest -q tests/full_v1/acceptance/test_checkout_command_variants.py --tb=short` 基線退出 1，12 失敗、27 通過。修正退出 0，39 通過。
- B `python3 -m pytest -q tests/full_v1/acceptance -rs` 修正退出 0，265 通過。
- C `python3 scripts/validate_repository.py` 退出 0，檢查原始檔、文件連結及 JavaScript。

僅驗證合成收據的離線認列。未驗證來源真偽，未執行資料庫、瀏覽器、供應商操作或部署。
母卡原交付、外部待驗與六十項業務實測均保留。
