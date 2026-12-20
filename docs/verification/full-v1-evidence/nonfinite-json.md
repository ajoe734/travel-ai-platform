# FV1-ACCEPT-DEV-15 離線證據 JSON 數值檢查

母卡 FV1-ACCEPT 接回點為 `scripts/full_v1_evidence.py` 的清單、歸屬索引與 JSON 收據匯入。三者共用 `parse_evidence_json`，本次以 `parse_constant` 拒絕未加引號的非法常數，沿用 `unique_object` 及既有 ValueError 處理。原始 .log / .txt 仍走 `read_raw_receipt`。未更動母卡候選或外部驗收。

## 重現與結果

基線為 dev `ea09ca089dc6d6b3e4b807bb86ec4c60d45d8c14`，修正與測試為 `40abfb13b45ff33b874553b81f913e820e5b56c1`。交審版僅再加入本文件，完整候選 SHA 以 handoff 為準。

沿用 `test_full_v1_evidence.py::sample` 和 `test_traceability_index_duplicates.py::isolated`。用下表 A 在基線加入同一測試檔即可重跑。每次只改一份輸入，對清單首列、索引根物件或 run.json 根物件，分別加入 extra 直接值與 extra 陣列內物件的 metric 值。逐一測試 NaN、Infinity、-Infinity。基線另逐次讀取 CLI stdout，18 組皆退出 0、complete 為真，60 列均 passed、無 issues 且帶 evidence。

| 驗收項 | 正式路徑 | 基線 → 修正版 | 證據 |
| --- | --- | --- | --- |
| 非法清單與歸屬索引 | main、read_matrix | 各 6 組誤認齊備 → 各退出 2、stdout 空白、stderr 含 invalid_json_constant | A |
| 非法共用收據 | read_receipt、prepare_receipt、audit | 6 組誤認齊備 → 各退出 1，59 列 not_run 且僅列 invalid_json_constant，無證據或申報摘要。獨立 supplier.json 的 V1-AT-059 仍 passed，run_id 為 synthetic-2 | A |
| 同名字串與合法數值 | parse_evidence_json | 三種輸入中的字串、零、負整數、小數和指數均維持退出 0、60 列通過 | A |
| 重複鍵與共用收據 | unique_object、read_matrix、prepare_receipt | 既有重複欄位、索引、共用 attempt 與 job 測試均通過 | B |
| 完整離線套件與儲存庫 | 下表 B、C | 修正版通過，同版 CI 與 Antigravity2 獨審待候選流程記錄 | B、C |

| 檢查 | 命令 | 本機結果 |
| --- | --- | --- |
| A | `python3 -m pytest -q tests/full_v1/acceptance/test_nonfinite_evidence_json.py --tb=no` | 基線退出 1，18 失敗、3 通過。修正版退出 0，21 通過 |
| B | `python3 -m pytest -q tests/full_v1/acceptance -rs` | 退出 0，226 通過，無跳過 |
| C | `python3 scripts/validate_repository.py` | 退出 0，原始檔、文件連結與 JavaScript 檢查通過 |

使用隔離環境 pytest 9.2.0。全部收據和供應商情境均為合成資料，僅驗證離線工具。未執行資料庫、瀏覽器、實際供應商操作或部署，未核實業務結果與收據來源，不能抵充母卡驗收。
