# FV1-IMPROVEMENT-DEV-5 快照時間識別 v1

基線為 f6fa2cf22b4dac06151b16f1a0c354c86ac54cc8。原卡 FV1-IMPROVEMENT 在
`services/insights/observation_window.py` 的 `observations` 接回
`calculate_periods`。單期 `calculate_observations` 也委派至同一路徑。

## 核對規則

`services/insights/improvement_metrics.py` 先依 tenant、store 篩選，按 kind
與來源時區分組。Work、Case 分別在各當地日區間內依店內 id 去重，含起不含迄。
`_unique_rows` 沿用 `services.authorization.temporal.parse_timestamp`
核對 UTC 時刻，缺少偏移即拒絕。時刻一致才以相同的 at 字串比較兩份
dataclass 的其餘欄位，保留原始快照及每個來源的證據。訂單與跨期規則不變。

## 驗證紀錄

基線加下列測試與修正提交 434a70254e6a18d54e7b68adf141239714f835d4
使用相同案例。最後候選只追加本紀錄，完整 SHA 由 handoff 與 PR head 核對。
測試檔為 `tests/full_v1/improvement/test_snapshot_instant_identity.py`。
系統 Python 初次缺 pytest，改用獨立環境 Python 3.12.3、pytest 9.2.0。
使用合成 Source，直接執行正式計算，未替換業務函式。

| 驗收情境 | 原始碼依據 | 基線 → 修正 | 案例與命令索引 | 待驗範圍 |
| --- | --- | --- | --- | --- |
| 同一時刻不同表示 | _unique_rows 原先直接比較整列 | Work、Case 均拋出 conflicting work or case snapshot → 交換輸入順序或對調 ref 的時間寫法仍一致，保留兩份來源證據 | test_equivalent_replay，A、B | 正式來源留母卡 |
| 真衝突及缺時區 | _validate、parse_timestamp、_unique_rows | 兩入口修正前後均拒絕相差一秒、人工補救或解決狀態不同、無偏移 | test_reject_conflict，A、B | 無外部依賴 |
| 分母與隔離 | _measures、calculate_periods | 基線衝突中止 → 人工補救只入分母，自動成功 1/2。三案含一件未知，解決率 1/2。臺北午夜歸後期，迄點排除，UTC 獨立，跨租戶與跨店排除 | test_equivalent_replay、test_local_midnight_and_scope，A、B | 持久 Work 留母卡 |
| 整體改善回歸 | calculate_observations、calculate_periods | 同版兩入口結果一致，回歸及靜態檢查通過 | A、B、C | Antigravity2 獨審與 hosted CI 待同版候選 |

- A `python3 -m pytest -q tests/full_v1/improvement` 基線退出 1，4 失敗、52 通過。修正退出 0，56 通過。兩次均另有 9 個子測試通過，無跳過。
- B `python3 -m pytest -q tests/full_v1/improvement/test_snapshot_instant_identity.py` 修正退出 0，16 通過。基線另以單期入口直接傳入 ref a、b 各一筆同 id 的 2026-12-01T00:00:00Z 與 2026-12-01T08:00:00+08:00，Work、Case 均重現上述例外。
- C `python3 scripts/validate_repository.py` 基線與修正均退出 0。未執行資料庫、瀏覽器、真實供應商、部署或原卡整體外部驗收。
