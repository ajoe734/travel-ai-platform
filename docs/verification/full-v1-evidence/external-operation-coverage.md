# FV1-ACCEPT-DEV-7 第 059 項逐操作收據

FV1-ACCEPT 合併後沿用 `python3 scripts/full_v1_evidence.py SHA rows.json`，依 `gaps[].issues` 補證。未變更原卡或其候選。首次交審，無前輪退修。

[矩陣 V1-AT-059](../../architecture/travel-ai-operating-heart/14-full-v1-acceptance.md) 要求讀取、寫入、查核、轉接。[能力契約](../../../specs/full_v1/capabilities/README.md) 分開描述各渠道的 read、send、send.lookup 和 transfer。收據沿用 `tests/full_v1/acceptance/test_full_v1_evidence.py::sample` 的分類名稱 read、write、verify、transfer，各一次、順序不限。供應商個別方法名不當作分類別名。未知值即使附在四項之後也拒絕，避免拼錯的操作被忽略。

## 最小重現

基線 `c1a860cc83f8b48d0d4d0de10519a4f3fa8f8281` 與修正版 `178ba812d1fc5d1863a8e5be734fde068d3dbb87` 均在 Python 3.12.3、pytest 9.2.0 執行下列探測。後續只補本文，完整候選 SHA 見 handoff。

```bash
PYTHONPATH=tests/full_v1/acceptance python3 - <<'PY'
from test_full_v1_evidence import sample, audit, run, write, Path, json
from tempfile import TemporaryDirectory
with TemporaryDirectory() as d:
    p = Path(d)
    rows, _ = sample.__wrapped__(p)
    f = p / "supplier.json"
    write(f, dict(json.loads(f.read_text()), operations=["read"]))
    report = audit(p, rows)
    cli = run(p, rows)
    print(report, cli.returncode, json.loads(cli.stdout) == report)
PY
```

兩次探測本身退出 0，兩版的 CLI JSON 均等於 audit。舊版 complete=true、passed=60、gaps=[]，CLI 退出 0。修正版 complete=false、passed=59、external_pending=1，唯一缺件為 059 的 missing_operation_write、missing_operation_verify、missing_operation_transfer，CLI 退出 1。

## 驗收對照

`scripts/full_v1_evidence.py` 的 main → audit → check_row 在原有候選、執行綁定和案例結果檢查後，直接取代 059 僅驗非空的判斷。僅對允許的字串計數，物件等非字串不會引發雜湊錯誤。下列 A 使用相同新增測試先跑基線腳本再跑修正版。B、C 在修正版執行。

| 驗收項 | 依據與修改位置 | 舊版 → 修正版 | 命令與結果 | 限制 |
| --- | --- | --- | --- | --- |
| 單讀與逐一移除四項 | check_row、test_invalid_operations | 誤通過 → 逐一列出 missing_operation_名稱 | 探測及 A，CLI 0 → 1 | 合成資料 |
| 重複讀取、完整後重複任一項、未知值單獨或混入 | 同上 | 誤通過 → duplicate_operation_名稱 或 invalid_operation，保留所有缺項 | A，CLI 0 → 1 | 非陣列另報 invalid_operations，空陣列列出四項缺失 |
| 完整逆序與模擬環境 | test_complete_operations | 兩版均接受 supplier_test、production，mock 仍為 external_pending | A，CLI 分別為 0、0、1 | 僅環境欄位為合成標記 |
| 其餘 59 項、候選、重播、原始日誌 | check_report 比較整份 CLI 與 audit，既有 acceptance 套件 | 單讀從 60 改為 59 通過，其他列無缺件 | B、C 均退出 0 | 未執行資料庫、瀏覽器或部署 |
| 同版獨審及 CI | Antigravity2 核對 check_row 原判斷已移除與上述回歸 | 首次交審，無舊審查 | 待 handoff 同版審查及 hosted CI | 尚未合併或正式驗收 |

- A `python3 -m pytest -q tests/full_v1/acceptance/test_external_operation_coverage.py --tb=no` 舊版退出 1，17 失敗、3 通過。修正版移除顯示參數 --tb=no，退出 0，20 通過。
- B `python3 -m pytest -q tests/full_v1/acceptance` 123 通過，無跳過。
- C `python3 scripts/validate_repository.py` 通過，涵蓋原始檔、文件連結與 JavaScript 語法。

正式驗收仍由 FV1-ACCEPT 分辨即時通話與音訊訊息，逐渠道核對真實帳號、環境、各操作權限與供應商測試證據。本卡未接觸真實帳號或供應商，離線結構通過不證明能力已開通或操作成功。
