# FV1-ACCEPT-DEV-11 六十項逐列證據

基線為含 #191 的 dev `2eb1eda5e60509bc61cd2aec6faf52fff0e20d75`。實作與測試版為 `238881e12238934039c5c3cbe10952c8a237fd46`，其後只補本文件。FV1-ACCEPT 合併後可在[原始紀錄匯入](ci-receipt-import.md)產生報告時接回，沿用原清單與[驗收矩陣](../../architecture/travel-ai-operating-heart/14-full-v1-acceptance.md)。本卡未改母卡候選或外部驗收。

## 核對方式

執行 `python3 scripts/full_v1_evidence.py "$CANDIDATE_SHA" rows.json > report.json`。退出 0 表示同版證據齊備，1 表示有缺件或清單列錯誤，2 表示無法解析輸入。前兩者均可查詢下列內容。

- `rows` 依矩陣順序各列一次，保留 id、features、expected、可用的 tasks、status、issues。未知編號另列 errors。counts 統計逐列狀態，gaps 保留有問題的列及舊欄位。
- 用 `jq '.rows[] | select(.id == "V1-AT-001")' report.json` 取得一列。以清單目錄為基準，對 evidence.receipt 執行 `sha256sum` 比對 raw_sha256。再核對 case、candidate_sha、run_id。run_attempt 和 job 僅取該列或收據明列且一致的值，輪次正規化為字串。原始日誌另有 checkout_count，執行識別來自清單。
- 唯一且符合申報的失敗、略過也能追溯，仍計入缺件。無效、多義、重複案例與待驗列不附 evidence，也不列入 raw_receipts.cases。報告不回傳日誌。059 仍要求 supplier_test 或 production、相符環境、非空 account_scope 及 read、write、verify、transfer 各一次。

## 本機證據

[新測試](../../../tests/full_v1/acceptance/test_evidence_row_trace.py)沿用既有 sample、run 與 audit，執行[正式工具](../../../scripts/full_v1_evidence.py)。下列命令使用 /tmp/fvenv 的 pytest 9.2.0。

| 驗收情境 | 修改位置與重現 | 結果 |
| --- | --- | --- |
| 兩種有效來源 | 基線只加 test_two_sources，執行 `python3 -m pytest -q tests/full_v1/acceptance/test_evidence_row_trace.py`。CLI 退出 1，通過 2 列、缺 58 列，讀 rows 發生 KeyError，pytest 退出 1 | 修正後同一 CLI 仍退出 1，兩列可核對，58 列標 missing_id。新檔全跑 4 通過，退出 0 |
| 位元組與識別 | read_receipt 讀一次再解析與計算摘要。test_shared_receipt_snapshot 在讀後替換檔案，test_two_sources 使用 CRLF 與自報假摘要 | 共用 JSON 只讀一次，兩種摘要均符合原檔，未洩漏日誌標記或補造輪次 |
| 順序、缺件與外部限制 | check_row 回傳判定與來源，audit 在重複案例排除後產生 rows 和原始日誌索引。test_mixed_matrix 反序輸入含缺號、重號、重案、異版、矛盾識別、多義結果及 059 缺件 | CLI 與正序 audit 相同。60 列中通過 50、失敗 1、略過 1、未執行 7、外部待驗 1。test_raw_ambiguous_and_json_receipt_binding 另驗全齊退出 0、異版及多義無證據、短 SHA 退出 2 |
| 完整離線回歸 | `python3 -m pytest -q tests/full_v1/acceptance` 與 `python3 scripts/validate_repository.py` | 175 通過、0 失敗、0 略過，儲存庫檢查通過，均退出 0。Antigravity2 獨審與同版 CI 待候選流程記錄 |

合成樣本只驗證離線報告。未驗收來源真偽、業務結果、資料庫、瀏覽器、真實供應商或部署，不計入正式六十項驗收。
