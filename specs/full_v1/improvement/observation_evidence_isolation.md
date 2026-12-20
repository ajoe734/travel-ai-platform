# FV1-IMPROVEMENT-DEV-11 觀察來源證據隔離

母卡 FV1-IMPROVEMENT 由 `InsightService.evaluate_observation_window` 接回。
[觀察期](observation_window.md) 的 `observations` 經 `calculate_periods` 產生前後期結果，
補入提案與期間後逐筆交給 `record_observation(conn, **item)`。單期入口
`calculate_observations` 沿用同一計算路徑。

[improvement_metrics.py](../../../services/insights/improvement_metrics.py) 的
`_group_metrics` 原先每群組每期只建一次證據。現在每次取得一個指標就重建清單及各來源字典，
維持 ref 排序與 ref、version、updated_at、status、promotion 五個純量欄位。
來源篩選、去重、指標定義及版本皆沿用原契約。`_measures` 逐筆建立 numerator，
Profit 的 missing_costs 另建字典。denominator、coverage、observed_facts 及其字典、
hypotheses 皆逐筆建立，stale_sources 已逐筆複製。

## 驗收紀錄

基線 `346e8fc756be79fa1acb1773d541a1d58583c86d` 加入[同一測試檔](../../../tests/full_v1/improvement/test_observation_evidence_isolation.py)，
實作與測試 `3b3f2ad0c28f4be536caccde933688b6ad58fd2d`。後續只補本紀錄，候選完整 SHA 見本卡 handoff。

| 觸發與驗收 | 位置及案例 | 基線 → 實作 | 命令與限制 |
| --- | --- | --- | --- |
| 同組 Revenue、Profit 證據相等且物件獨立 | _group_metrics、test_periods_and_currency_groups | 兩期共走訪 78 個清單或字典，僅 66 個不同物件 → 全部獨立 | A、B，合成快照 |
| 改版本、刪除、追加 | test_single_period_evidence | 各自修改首筆後，第二筆 Profit 均與事前深複製不同 → 其餘完整觀察、原來源及重算均不變 | A，記憶體輸出 |
| 單期與跨期、幣別與去重 | calculate_periods、test_periods_and_currency_groups | 前後均與逐期結果相等。前期 JPY 500／470，成本覆蓋 0/1；已核實重複訂單 USD 90／70 僅計一次，後期 USD 190／170，各分母為 1 | A、B，未接帳務 |
| 持久化輸入 | [service.py](../../../services/insights/service.py) record_observation、test_window_record_payload | 前後均通過。六筆結果經正式驗證及雜湊，保留來源順序與五欄內容 | A，僅模擬 [create_insight](../../../db/repository/insight_repository.py) 寫入邊界，未驗 PG |

- A `python3 -m pytest -q tests/full_v1/improvement/test_observation_evidence_isolation.py --tb=line`，pytest 9.2.0。基線退出 1，4 敗 1 過。實作退出 0，5 過。
- B `python3 -m pytest -q tests/full_v1/improvement`，退出 0，181 過、9 子測試過，無跳過。`python3 scripts/validate_repository.py` 靜態檢查退出 0。
- 同版 CI 與 Antigravity2 獨審由候選流程追蹤。未執行資料庫、瀏覽器、真實供應商或部署。正式帳務、發布、渠道及持久 Work 驗收保留於母卡。
