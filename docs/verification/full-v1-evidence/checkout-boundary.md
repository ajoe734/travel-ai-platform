# FV1-ACCEPT-DEV-6 檢出步驟與收據版本

原卡 FV1-ACCEPT 保留候選、正式收證與外部驗收。接回 [CI 原始紀錄匯入](ci-receipt-import.md) 第 3a 項，manifest 的 .log／.txt 經 scripts/full_v1_evidence.py 的 read_raw_receipt → parse_ci_log。JSON 收據與矩陣規則不變。

基準 `3c059cbb3ec4101b1430caccba2b739afa6dc581`，修正與測試 `81f44ad76309d96a300f26d6f7a4652443d75db4`。後續文件提交的完整候選 SHA 以本卡 handoff 為準。Python 3.12.3，pytest 9.2.0（系統缺 pytest，使用暫存 venv）。

## 重現與逐項核對

沿用 test_ci_receipt_import.py 的 log_text、rows_for，V1-AT-001、002 分別對應 tests/test_flow.py::test_a、tests/test_flow.py::test_b[x]。首版及 manifest 用 757d54da36fa25764064f15d7c8de757fdc9f731，異版用 fd0450e26e71e9b98255d8b5cdd875ca092bcf66。主案例只將第二個 actions/checkout@v4 換成 actions/checkout@ v4。引號案例用兩次同版，逐次只去掉第二個命令或輸出的一側引號。

測試檔 tests/full_v1/acceptance/test_checkout_boundary.py 的 check_receipt 直接跑 audit 及 `python3 scripts/full_v1_evidence.py <首版SHA> <暫存manifest.json>`。兩版完整 JSON 均一致。只有兩案具備綁定，CLI 一律退出 1，須比對 counts.passed、raw_receipts 和兩案 gaps。下表拒絕均為 0 案、空 raw_receipts、兩案皆 ambiguous_checkout_sha。

| 觸發與測試 | 原始碼依據及修改 | 基準結果 → 修正結果 | 未驗範圍 |
| --- | --- | --- | --- |
| test_second_header 異版且 @ 後空白、@ 前空白或多餘文字 | parse_ci_log 以 RUN_GROUP 劃界，CHECKOUT_GROUP 先辨識完整名稱，再要求 @ 加非空且無空白的 ref | 誤認 2 案，只記 1 次檢出 → 拒絕 | 合成 log |
| test_second_checkout_quotes 與 test_unpaired_command_before_valid_command | CHECKOUT_CMD 抽出格式後只接受 %H 或成對單引號，FULL_SHA 要求 40 位小寫十六進位及對稱引號。任何一次格式不完整都記 None | 單側引號誤認 2 案 → 拒絕，後續合法命令也無法抵銷 | 合成 log |
| 同版、異版、相近 action 名稱與子群組 | 同檔正例及 test_ci_receipt_import.py 的 test_deidentified_50_step_boundary、test_same_version_results_between_checkouts_kept | 兩版皆保留同版 2 案及 2 次檢出，合法異版拒絕，checkout-helper 與 checkout/subaction 不增加檢出。子群組後輸出仍可核實，區段間重複結果仍拒絕 | 未連線供應商 |

## 本機命令與退出碼

| 命令 | 基準 | 修正 |
| --- | --- | --- |
| `python3 -m pytest -q tests/full_v1/acceptance/test_checkout_boundary.py` | 僅加入新測試，8 失敗、7 通過，退出 1 | 15 通過，退出 0 |
| `python3 -m pytest -q tests/full_v1/acceptance` | 原套件 88 通過，退出 0 | 103 通過，退出 0 |
| `python3 scripts/validate_repository.py` | 通過，退出 0 | 通過，退出 0 |

同版 hosted CI 與 Antigravity2 獨審待交審後由 FV1-ACCEPT-DEV-6 的 candidate lifecycle 記錄。未執行資料庫、瀏覽器、部署或外部驗收。合成案例不計入六十項正式收證。
