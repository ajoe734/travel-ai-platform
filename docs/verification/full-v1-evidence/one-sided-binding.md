# FV1-ACCEPT-DEV-8 單側執行識別驗證

母卡 FV1-ACCEPT 接回時沿用 `python3 scripts/full_v1_evidence.py SHA rows.json` 與 `gaps[].issues`。本卡只驗證離線判讀，未變動母卡或其候選。所有輸入均為合成資料，母卡仍須逐項核對同版真實證據、業務觀察結果、資料庫、模擬呼叫次數及供應商實測。第 059 項仍須確認環境、帳號範圍與 read、write、verify、transfer 各一次。

## 重現方式

基準 dev 為 `a3215d6f3c7ad612d86564442c2e8c22fba763ef`，程式與測試修正版為 `4c96552eb249abee3bafe3391ed1e0bb21b000c3`。後續僅新增本文，交審完整 SHA 見 handoff。兩版皆以 pytest 9.2.0 執行以下探測，探測程序退出 0，兩例的 CLI 報告與 audit 完全一致。

```bash
PYTHONPATH=tests/full_v1/acceptance python3 - <<'PY'
from test_full_v1_evidence import sample, audit, run, write, Path, json
from tempfile import TemporaryDirectory
for side in ("row", "receipt"):
    with TemporaryDirectory() as d:
        p = Path(d)
        rows, receipt = sample.__wrapped__(p)
        (rows[0] if side == "row" else receipt)["run_attempt"] = True
        write(p / "run.json", receipt)
        report, cli = audit(p, rows), run(p, rows)
        print(side, report["counts"], report["complete"], len(report["gaps"]),
              cli.returncode, json.loads(cli.stdout) == report)
PY
```

## 驗收對照

下表的窄測試使用 `python3 -m pytest -q tests/full_v1/acceptance/test_one_sided_binding.py --tb=no`，在基準套入新測試後為 20 failed、7 passed，退出 1。修正版移除 `--tb=no` 後為 27 passed，退出 0。

| 觸發情境 | scripts/full_v1_evidence.py 依據 | 基準 → 修正版 | 驗證與限制 |
| --- | --- | --- | --- |
| 僅清單第一列 run_attempt=true | check_row 對存在的欄位呼叫 normalize_binding_field，明列無效或正規化後不符均沿用欄名加 _mismatch | 60 passed、CLI 0 → 59 passed、1 not_run、CLI 1，只有 V1-AT-001 出現 run_attempt_mismatch | 上述探測及 test_invalid_binding_only_affects_references，僅合成清單 |
| 僅共用 run.json 明列無效識別 | prepare_receipt 快取來源，check_row 逐列驗證，不修改快取 | true 原為 60 passed、CLI 0 → 1 passed、59 not_run、CLI 1，supplier.json 的 059 保留 | 同一測試核對雙向布林、零、負數、前導零、小數、null、空白與非字串 job，正反序報告相同 |
| 合法單側或皆省略選填欄位 | 正規化只處理明列值，read_receipt 仍要求 run_id | 兩版均通過 | test_valid_optional_binding 涵蓋正整數、字串與 job，未驗來源真偽 |
| 原始日誌及 059 | prepare_receipt 仍要求完整綁定，check_row 保留外部條件 | 兩版原始日誌缺 job 皆為 missing_job、CLI 1，另一筆完整綁定通過。059 規則未修改 | test_raw_log_still_requires_job 及完整回歸的 test_external_operation_coverage.py，未執行外部操作 |

修正版執行 `python3 -m pytest -q tests/full_v1/acceptance` 共 150 passed，無失敗或跳過，退出 0。`python3 scripts/validate_repository.py` 退出 0，核對 12 份原檔、616 個文件連結與 5 個 JavaScript 腳本。未執行資料庫、瀏覽器、真實供應商或部署驗收。Antigravity2 獨審與 CI 依交審候選另記。
