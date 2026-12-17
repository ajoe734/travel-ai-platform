# FV1-ACCEPT-DEV-5 清單與 JSON 收據的執行識別

母卡 FV1-ACCEPT 合併後沿用 `python3 scripts/full_v1_evidence.py SHA rows.json` 的缺件報告，逐列查看 `gaps[].issues`。本卡未改母卡候選，合成結果不計入 60 項正式驗收。

## 重現與版本

指定基線 `d18de64ef82e1fc88afe15a9f0169cca72376959` 已包含在 Supervisor 分配的 dev 工作樹起點 `bae0103ce06aa4687835362fb9ca42bad1538133`。兩版的腳本和 acceptance 目錄沒有差異。以下舊版結果取自工作樹起點，修正版程式與測試為 `c534f33f10fed2a46bea6df22a57debae72a8117`，後續僅補本文。交審 SHA 以 handoff 為準。

修正前後均執行下列探測。沿用 test_full_v1_evidence.py 的 sample，保留 run.json 的 synthetic-1 和相同候選、案例，僅在第一列指定 synthetic-2。

```bash
PYTHONPATH=tests/full_v1/acceptance python3 - <<'PY'
from test_full_v1_evidence import sample, audit, run, Path, json
from tempfile import TemporaryDirectory
with TemporaryDirectory() as d:
    p = Path(d)
    rows, receipt = sample.__wrapped__(p)
    rows[0]["run_id"] = "synthetic-2"
    report = audit(p, rows)
    cli = run(p, rows)
    print(receipt["run_id"], rows[0]["id"], report, cli.returncode, json.loads(cli.stdout)==report)
PY
```

兩次探測退出 0，audit 與 CLI 報告均相同。舊版 complete=true、passed=60、gaps=[]，CLI 退出 0。修正版 complete=false、passed=59、not_run=1，唯一缺件為 V1-AT-001 的 run_id_mismatch，CLI 退出 1。

## 驗收對照

`scripts/full_v1_evidence.py` 的 read_receipt 仍檢查 JSON 的必要 run_id、候選和 log。prepare_receipt 依路徑快取讀取結果，check_row 每列重新比較雙方明列的欄位。run_id 與 job 去除首尾空白，run_attempt 沿用正整數或無前導零的十進位字串規則。原始日誌仍須完整綁定，JSON 不參與原始摘要分組。

| 驗收項 | 程式與測試依據 | 舊版 → 修正版 | 命令與退出碼 | 限制 |
| --- | --- | --- | --- | --- |
| run_id 矛盾 | check_row、test_run_id_conflict | 誤通過 → 僅矛盾列缺件 | 上述探測，CLI 0 → 1 | 合成 |
| 可省略欄位 | test_optional_fields_and_normalization | 兩版均通過，JSON 不列入 raw_receipts | A，該例均通過 | 合成 |
| attempt 與 job | normalize_binding_field、test_shared_receipt_checks_each_row | 60 通過 → 57 通過，001 同列列出 run_attempt_mismatch 和 job_mismatch，003 拒絕布林值，004 僅 job 不符 | A，兩種順序均由失敗轉通過 | 合成 |
| 共用快取 | prepare_receipt、check_row | 正反序都漏報 → 兩序均只拒絕上述三列 | A，1 → 0 | 合成 |
| 原始日誌、重複欄位、外部證據 | test_ci_receipt_import、test_receipt_content_binding、test_duplicate_json_fields、test_full_v1_evidence | 修正版完整回歸通過 | B、C 均為 0 | 未連接真實供應商 |

Python 3.12、pytest 9.2.0。A 在舊程式搭配新增測試時 3 失敗、1 通過，修正版 4 通過。B 共 88 通過，無跳過。C 為靜態檢查。

```bash
# A
python3 -m pytest -q tests/full_v1/acceptance/test_json_receipt_binding.py
# B
python3 -m pytest -q tests/full_v1/acceptance
# C
python3 scripts/validate_repository.py
```

未執行資料庫、瀏覽器、上線或外部操作。Antigravity2 獨審、同版 hosted CI 與合併由候選流程記錄。
