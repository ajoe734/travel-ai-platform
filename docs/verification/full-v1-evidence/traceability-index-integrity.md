# FV1-ACCEPT-DEV-14 歸屬索引完整性

原卡 FV1-ACCEPT 從 `scripts/full_v1_evidence.py` 的 `main → read_matrix → audit` 接回。
`read_matrix` 讀取可選的 `docs/verification/full-v1-traceability.json` 時沿用
`parse_evidence_json`，任一物件內出現重複鍵就停止，沿用 CLI 的輸入錯誤流程。
正式矩陣、索引與原卡候選均未修改。

## 版本與重跑方式

指定基準 `5f3d077e3d85fa42559cbf84391e1622bc4a9fb2` 至工作樹起點
`a2cd792fda59acfdd24e69e149a5fbae82159a39` 的腳本、索引與既有驗收測試無差異。
下列版本可在各自隔離副本以 Python 3.12.3、pytest 9.2.0 重跑。

- 舊版加回歸測試 `e18b31b95ac0a9296dee29dcbaf810d74c8c5f41`。命令 A 退出 1，16 失敗、1 通過。
- 修正版 `06ac02141d9c1b76cfc06b22ec3665b376ac298d`。命令 A 退出 0，17 通過。命令 B 退出 0，205 通過，無跳過。命令 C 退出 0。後續僅補本紀錄。

```sh
# A
python3 -m pytest -q tests/full_v1/acceptance/test_traceability_index_duplicates.py
# B
python3 -m pytest -q tests/full_v1/acceptance
# C
python3 scripts/validate_repository.py
```

## 逐項證據

| 觸發情境 | 原始碼與測試 | 舊版 → 修正版 | 命令與證據 | 限制 |
| --- | --- | --- | --- | --- |
| 60 項中重複 V1-AT-001 | `ambiguous_index` 以 `duplicate` 組合原始 JSON 成員，保留全部編號 | 實讀兩次皆 60 項，替代值在前得到 FV1-ONBOARD，在後得到 fixture-other → 兩序都拒絕 | A 的 `test_duplicate_ownership`，版本與退出碼見上 | 僅暫存索引 |
| acceptance、編號、features、tasks 各兩序 | `read_matrix` 改用 `parse_evidence_json` | 7 例未拋錯，僅錯誤 features 在後時報功能群不符 → 8 例均拋出 duplicate_json_field | A 的 `test_duplicate_ownership` | 不判定任務內容真偽 |
| 合法索引與缺省索引 | `test_optional_ownership` 逐項比對後移除暫存索引 | 前後皆完整對應 60 項，缺省時保留 features、expected 且無 tasks | A 及 B 的 `test_read_actual_matrix_and_optional_ownership` | 僅驗證映射 |
| CLI 與清單、收據回歸 | `test_cli_rejects_duplicate_ownership` 以正式腳本副本執行 `main` | 7 例退出 0，另 1 例為功能群錯誤 → 8 例均退出 2，stderr 含 duplicate_json_field，stdout 空白 | A、B，C 另核對儲存庫 | 沿用合成清單與收據 |

本卡只驗離線資料完整性。未執行資料庫、瀏覽器、供應商操作或部署，不認列任何業務實測。
外部驗收仍由 FV1-ACCEPT 追蹤，候選獨審交 Antigravity2。
