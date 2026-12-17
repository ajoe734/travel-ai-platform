# FV1-IMPROVEMENT-DEV-10 純日期邊界

基線為含 `1227d941` 的 dev `f1870db56883d97597ccc97c9a9cf03c8ed390f9`。
本次補充 [觀察期間邊界](observation_boundaries.md) 的輸入契約。只改指標計算，
正式來源與持久 Work 的驗收由母卡 FV1-IMPROVEMENT 接回，母卡候選維持原狀。

`services/insights/improvement_metrics.py` 的 `calculate_observations` 將起迄日交給
`calculate_periods`。後者在比較順序、遍歷來源及呼叫 `local_cutoffs` 前要求每項
`type(day) is date`。任一項不合格即整批拋出
`ValueError("invalid observation period or minimum sample")`，不解析字串、不截去時間。
`services/insights/observation_window.py` 的 `_boundaries` 已採相同型別限制，
`window` 維持 `INVALID_OBSERVATION_WINDOW`，`observations` 仍將已解析的相鄰三日界傳入共用入口。

## 重現與驗證

以新增測試檔的 CRM、SCOPE 呼叫
`calculate_observations([CRM], start=NOON, end=NEXT_NOON, **SCOPE)`。
基線將 2026-01-01、02 兩日中午改成 UTC 00:00，誤計 1 日 06:00 的案件，分母為 1。
修正提交為 `1fd1ac9de3a78b792ec1cc99a1cd197a2d478c72`，交審版只再補本文件。
下列命令於工作樹根目錄執行，使用 Python 3.12.3、pytest 9.2.0。

1. `/tmp/fvenv/bin/python -m pytest -q tests/full_v1/improvement/test_metric_boundary_types.py --tb=line`。基線加同一測試檔為 16 失敗、2 通過（退出 1），修正後 18 通過（退出 0）。
2. `/tmp/fvenv/bin/python -m pytest -q tests/full_v1/improvement/ --tb=line`。176 通過、9 子測試通過（退出 0）。兩組均無略過。
3. `python3 scripts/validate_repository.py`。儲存庫靜態檢查通過（退出 0）。

| 驗收情境 | 依據與修改位置 | 基線 → 修正結果 | 命令與證據 | 未驗範圍 |
| --- | --- | --- | --- | --- |
| 單期、跨期及帶時區中午 | calculate_periods 型別檢查 | 接受日期時間 → 兩入口均回期間錯誤 | 1，test_reject_non_date_bounds | 使用本機 UTC 快照 |
| 混合型別、子類、內部非法值、空來源 | 同一檢查先於比較 | TypeError、進入子類比較或空結果 → 一致拒絕 | 1，同上及 test_reject_invalid_interior_boundary | 無外部 I/O |
| 合法日界及觀察窗錯誤 | window、calculate_observations | 前後均保留分母 1、0 與空來源結果，觀察窗錯誤不變 | 1，test_valid_dates_keep_local_day_and_empty_source_behavior、test_window_keeps_its_own_error | 未寫入資料庫 |
| 跨日、夏令時間、新鮮度、樣本 | local_cutoffs、_group_metrics 沿用 | 修後通過 23、25 小時日界與快照回歸 | 2，test_metric_period_boundaries.py、test_snapshot_freshness.py | 未接真實供應商 |
| 同版交審 | 本文件與上述程式、測試 | 本機回歸與靜態檢查通過 | 1–3，完整候選 SHA 以 handoff 為準 | 待 Antigravity2 獨審、CI、合併。未部署或執行外部驗收 |
