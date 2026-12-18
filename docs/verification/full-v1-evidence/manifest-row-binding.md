# FV1-ACCEPT-DEV-12 清單列摘要

合併後，原卡 FV1-ACCEPT 在[逐列證據核對](row-trace.md)接回。沿用
`python3 scripts/full_v1_evidence.py "$CANDIDATE_SHA" rows.json > report.json`。
保存本次清單及原始收據，依 id 對照 report.json 的 rows。先比對
`manifest_row_sha256`，再以 `evidence.raw_sha256` 核對收據原始位元組及核查執行識別。
同一收據可以對應不同申報，單看收據無法辨識觀察結果變動。

## 從原清單獨立重算

取唯一對應的原清單物件 row。保留下列欄位中實際存在的鍵與解析後原值，
包括空白、相對路徑寫法及輪次型別。缺欄不補 null，不從收據補值，忽略額外欄位。
以下 Python 片段產生小寫十六進位摘要，無尾端換行。

```python
import hashlib
import json

fields = "id candidate_sha case entry environment data_source expected observed status receipt run_id run_attempt job".split()
claim = {k: row[k] for k in fields if k in row}
payload = json.dumps(claim, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
```

[正式工具](../../../scripts/full_v1_evidence.py)的 audit 在 check_row 核對後排除重複案例，
只在附 evidence 時從同一解析列計算摘要。已核實的 failed、skipped 仍列入 gaps，
其中保留列摘要，略過可缺 observed。未核實列無兩種證據。退出 0 表示同版資料齊備，
1 表示有缺件或錯誤，2 表示輸入無法解析。

## 驗證紀錄

基線 `77424030ae9b7d4ffe92d08393f19d339135e4fd`，實作及測試版
`0500d1749d3dd87d205d4ea7da66bb48394ee388`，其後僅補本文件。
以 /tmp/fvenv 的 pytest 9.2.0 執行[回歸案例](../../../tests/full_v1/acceptance/test_manifest_row_binding.py)。
基線只新增 test_observed_only，執行
`python3 -m pytest -q tests/full_v1/acceptance/test_manifest_row_binding.py`。
其餘項目為新增契約與既有判定回歸，均納入下表完整測試。

| 驗收情境 | 依據與結果 | 限制 |
| --- | --- | --- |
| 同收據改觀察 | test_observed_only 沿用 mixed，固定 SHA、case、run 和收據。舊 CLI 兩次退出 0、stdout 完全相同，測試退出 1。修正後只有首列摘要不同，兩次仍退出 0 | 合成觀察 |
| 六十列、順序與敏感標記 | test_recompute_from_manifest 反轉列與鍵，CLI 退出 0，與正序 audit 一致。逐列重算相符，未輸出申報及日誌標記 | 合成 JSON 與原始日誌 |
| 逐欄差異 | test_each_field 驗證 manifest_row_sha256 的 13 欄，入口、環境、來源、預期另走 audit。變更預期時同步調整記憶體矩陣 | 未修改正式矩陣 |
| 缺件與多義 | test_only_verified_rows 驗證缺觀察、多義、重案、缺號、重號、未跑、狀態不符及 059 缺外部範圍均無摘要，CLI 退出 1 | 059 未連供應商 |
| 原有判定及退出碼 | `python3 -m pytest -q tests/full_v1/acceptance` 共 179 通過、0 失敗、0 略過，含無效 SHA 退出 2。`python3 scripts/validate_repository.py` 通過，兩命令均退出 0 | 同候選 CI 與 Antigravity2 獨審待交接 |

摘要只能追溯申報，無法證明真實性。未執行資料庫、瀏覽器、供應商整合或部署。
原卡候選不變，業務獨審及外部驗收仍由原卡負責。
