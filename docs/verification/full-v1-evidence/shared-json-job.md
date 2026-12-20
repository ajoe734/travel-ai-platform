# FV1-ACCEPT-DEV-13 共用 JSON 收據的工作識別

母卡 FV1-ACCEPT 接回時沿用 `python3 scripts/full_v1_evidence.py SHA rows.json`，由 `gaps[].id` 和 `issues` 追查衝突，依原始執行來源分檔。未改母卡或其候選。

## 來源與判定

[JSON 綁定](json-receipt-binding.md)、[單側驗證](one-sided-binding.md) 和[共用輪次](shared-json-attempt.md)允許清單彙整多份收據、同一工作涵蓋多個案例。`scripts/full_v1_evidence.py` 的 `read_receipt` 讀取單一 run_id、候選與 log，RESULT 只解析案例和結果。現有產生範例 `tests/full_v1/acceptance/test_full_v1_evidence.py` 的 sample、write 以 run.json 和 supplier.json 分列來源。查核 scripts、工作流程及測試，未見同一 log 可逐案例綁定多個工作的契約或產生端。不同工作可在同一清單引用各自的 JSON。省略 job 時只能檢查申報一致性，無法從 pytest 文字證實工作身分。

基準 dev `878f50327464ecbc3020eb82cb793f7be19433e9` 含指定的 `0e85a0d099efa1750ca553a2ff16c39b41b773f9`。程式與測試版 `5e029593af9102f6484c5545e94fd78063cc071f` 後僅新增本文，交審版本見 handoff。以下兩版探測程序均退出 0，Python 3.12、pytest 9.2.0。CLI 退出碼另列於表內。

```bash
PYTHONPATH=tests/full_v1/acceptance python3 - <<'PY'
from test_full_v1_evidence import sample, run, audit, json, Path
from tempfile import TemporaryDirectory
with TemporaryDirectory() as d:
    p = Path(d)
    rows, receipt = sample.__wrapped__(p)
    rows[0]["job"], rows[1]["job"] = "unit", "integration"
    for order in (rows, rows[::-1]):
        report = audit(p, order)
        cli = run(p, order)
        assert json.loads(cli.stdout) == report
        print(cli.returncode, report["complete"], report["counts"],
              [(r["issues"], r.get("evidence", {}).get("job")) for r in report["rows"][:2]])
PY
```

| 驗收情境 | 依據與修改位置 | 基準 → 修正 | 命令與結果 | 限制 |
| --- | --- | --- | --- | --- |
| 同一收據省略 job，001、002 矛盾 | prepare_receipt 按解析路徑和欄位收集有效值，check_row 逐欄判定 | 正反序皆由 CLI 0、complete=true、60 passed 且分別回填 unit 和 integration → CLI 1、complete=false、58 passed、兩列 not_run 且 conflicting_job，移除兩列證據與申報摘要 | 上方探測兩序的 CLI JSON 皆等於 audit | 合成收據 |
| 合法彙整、空白、省略、無效值、收據明列工作 | normalize_binding_field 與 check_row | 保留不同檔案與同值，省略列不借用別列 job，無效或不符僅該列 job_mismatch | 下方窄測 | 未核實外部工作 |
| 別名、輪次和原始檔 | prepare_receipt 解析路徑，原始日誌仍按摘要核對 | 別名原漏報工作衝突 → 兩種衝突各自列出，原始檔維持 conflicting_receipt_binding | 下方完整回歸含 test_shared_json_attempt.py、test_receipt_content_binding.py | 未連線 CI |

- `python3 -m pytest -q tests/full_v1/acceptance/test_shared_json_job.py` 在基準套入新測試後 2 failed、7 passed（工作衝突與別名），修正後 9 passed，退出 0。
- `python3 -m pytest -q tests/full_v1/acceptance` 修正後 188 passed，無跳過，退出 0。`python3 scripts/validate_repository.py` 通過，退出 0。

未執行資料庫、瀏覽器、供應商操作或部署。合成資料不計入母卡正式業務驗收，059 仍需實際帳號範圍與四項操作證據。獨審與 hosted CI 待同版確認。
