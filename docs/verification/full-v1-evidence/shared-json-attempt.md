# FV1-ACCEPT-DEV-9 共用 JSON 執行輪次

母卡 FV1-ACCEPT 合併後沿用 `python3 scripts/full_v1_evidence.py SHA rows.json`，依 `gaps[].id`、`status` 與 `issues` 查核。未修改母卡與其候選。所有輸入均為合成資料，未執行資料庫、瀏覽器、供應商操作或部署，不能認列為正式驗收。059 的實際帳號範圍與四項操作仍由母卡驗證。

## 基準與邊界

dev `ca3bce4ea3d67e988eb32c6c2d36989e75db33f4` 已含 PR #168（`f1ee841084177238a85ca8d51413ccd5ec52f9c0`），兩者的腳本無差異。開工時未見其他開放 PR 修改該腳本。[CI 收據契約](ci-receipt-import.md) 區分不同輪次，[JSON 綁定](json-receipt-binding.md) 與 [單側驗證](one-sided-binding.md) 允許省略欄位。腳本的 read_receipt 以單一 run_id、候選與 log 表示一次執行，未見混用輪次的例外。

程式與測試版本為 `3e9597db40e0d2585708394ba35b2d88e6a2e66f`，後續僅新增本文。交審 SHA 以 handoff 為準。以下在兩版根目錄使用 Python 3.12、pytest 9.2.0 執行，探測程序均退出 0。

```bash
PYTHONPATH=tests/full_v1/acceptance python3 - <<'PY'
from test_full_v1_evidence import sample, run, audit, json, Path
from tempfile import TemporaryDirectory
with TemporaryDirectory() as d:
    p = Path(d)
    rows, receipt = sample.__wrapped__(p)
    rows[0]["run_attempt"], rows[1]["run_attempt"] = 1, 2
    for order in (rows, rows[::-1]):
        report = audit(p, order)
        cli = run(p, order)
        assert json.loads(cli.stdout) == report
        print(receipt["run_id"], "run_attempt" in receipt, cli.returncode, report["counts"],
              [(g["id"], g["status"], g["issues"]) for g in report["gaps"]])
PY
```

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼與證據 | 未驗項與限制 |
| --- | --- | --- | --- | --- |
| 001、002 共用 run.json，run_id 為 synthetic-1，收據省略輪次 | scripts/full_v1_evidence.py 的 audit 先由 prepare_receipt 依解析路徑彙集有效輪次，再由 check_row 核對 | 兩列 passed、全 60 通過 → 001 與 002 各為 not_run、conflicting_run_attempt，003 至 060 均 passed | 上述探測正反序 CLI 0 → 1，兩版 CLI 均與 audit 相同 | 合成 |
| 同值、省略、單側無效 | normalize_binding_field、test_equivalent_and_omitted_attempts、test_invalid_attempt_is_local | 兩版 1、"1"、" 1 " 與省略均通過，無效值僅該列 run_attempt_mismatch | 下列 A，7 項兩版均通過 | 合成 |
| 解析路徑與 059 隔離 | test_resolved_path_and_independent_receipts | 舊版僅拒絕 005 → 符號連結與原路徑的 001、002、004 均拒絕，005 保留原錯誤。同內容另一檔 003 與 supplier.json 的 059 通過 | A，兩個衝突案例由失敗轉通過 | 無真實供應商 |
| 明列收據輪次、原始日誌及重複案例 | test_json_receipt_binding.py、test_ci_receipt_import.py、test_receipt_content_binding.py、test_full_v1_evidence.py | 收據明列時仍逐列比對，原始日誌仍依摘要判斷，duplicate_case 保留 | B，修正版通過 | 未驗來源真偽 |
| 整體回歸與文件 | 正式 CLI、audit 與儲存庫檢查 | 修正版通過 | B、C | hosted CI、獨審與合併待候選流程 |

- A `python3 -m pytest -q tests/full_v1/acceptance/test_shared_json_attempt.py`，同一測試檔先在基準腳本執行，2 failed、7 passed，退出 1。修後 9 passed，退出 0。
- B `python3 -m pytest -q tests/full_v1/acceptance`，159 passed，退出 0，無跳過。
- C `python3 scripts/validate_repository.py`，退出 0，靜態檢查通過。
