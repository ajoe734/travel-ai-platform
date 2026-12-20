# FV1-ACCEPT-DEV-10 同一步驟混合 git log 命令

基線為 dev `c1278109bdc81cc6cc87260459a1f740af9c1f1b`，包含指定的 `3c3d966172477296450a31e83045ad8e9bb8eadc`。開工時未見修改同檔的開放 PR。修正與測試版本為 `344aae45a5b83322475b509a3976779d8157b5bf`，後續只補本文件。合併後由 FV1-ACCEPT 沿用[原始紀錄匯入規則第 3a 項](ci-receipt-import.md)，原卡候選與外部驗收維持原流程。

## 正式入口與重現

在基線只加入 [新測試](../../../tests/full_v1/acceptance/test_mixed_checkout_commands.py)，再於修正版執行相同命令。沿用 test_ci_receipt_import.py 的 log_text、rows_for 與 test_checkout_boundary.py 的 check_receipt。合成 job.log 同一 checkout 群組已有合法命令及完整 CANDIDATE，在其前或後插入 `[command]/usr/bin/git log -1 --format %H`。輸出分別為 MERGE、缺行及 CANDIDATE。

每例都執行正式 audit 與 `python3 scripts/full_v1_evidence.py 757d54da36fa25764064f15d7c8de757fdc9f731 <暫存目錄>/manifest.json`，兩者完整 JSON 相同。僅 V1-AT-001、002 具備綁定，整體 CLI 修前後均退出 1。以下拒絕均指 counts.passed 為 0、raw_receipts 為空，兩案各回報 ambiguous_checkout_sha。

| 驗收情境 | 原始碼依據與修改位置 | 基線 → 修正 | 證據與限制 |
| --- | --- | --- | --- |
| 異版、無輸出、同版各兩種順序 | scripts/full_v1_evidence.py 的 parse_ci_log 原本只辨識含等號的命令。GIT_LOG_CMD 先辨識 git log，再核對參數，無法核實時保留 None，由 read_raw_receipt 拒絕 | 六例均誤認 2 案，checkout_count 為 1 → 六例均拒絕 | test_unverified_command，合成日誌 |
| 裸 git log、帶 --oneline | 同一參數檢查 | 各誤認 2 案 → 拒絕 | test_command_boundaries |
| 合法同版、echo、log-helper、下一步的一般 git log | 保留 FULL_SHA、執行檔與子命令邊界、RUN_GROUP | 均維持 2 案，檢出次數依序為 2、1、1、1 | test_command_boundaries。修正後全部 12 例逐位元組核對原始收據未變 |
| 離線回歸與獨審 | 下列命令及本卡候選紀錄 | 本機通過，Antigravity2 獨審與同版 hosted CI 待交接後記錄 | 未執行資料庫、瀏覽器、供應商、部署或外部驗收，合成結果不計入六十項實際驗收 |

## 本機檢查

使用 Python 3.12 暫存虛擬環境與 pytest 9.2.0。

| 命令 | 基線 | 修正 |
| --- | --- | --- |
| `python3 -m pytest -q tests/full_v1/acceptance/test_mixed_checkout_commands.py` | 實跑 12，8 失敗、4 通過、0 略過，退出 1 | 實跑 12，全通過、0 略過，退出 0 |
| `python3 -m pytest -q tests/full_v1/acceptance` | 未跑 | 實跑 171，全通過、0 略過，退出 0 |
| `python3 scripts/validate_repository.py` | 未跑 | 通過，退出 0 |
