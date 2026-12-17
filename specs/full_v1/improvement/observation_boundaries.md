# FV1-IMPROVEMENT-DEV-7 觀察期日期邊界修訂

母卡 FV1-IMPROVEMENT 從 [InsightService.set_observation_window 與 evaluate_observation_window](../../../services/insights/service.py) 接回。[觀察期 v1](observation_window.md) 的事件、來源與版本契約不變。正式來源、商家交付與外部驗收仍由母卡負責。

[window 與 observations](../../../services/insights/observation_window.py) 共用 _boundaries。以當地日期差回推等日數前期，三個當地午夜都必須可轉為 UTC，且轉換後嚴格遞增。UTC 僅用於驗證，[calculate_periods](../../../services/insights/improvement_metrics.py) 仍以當地日期分期，兩期都含起不含迄。日期下溢、UTC 溢位或跳日造成零長度時拋出 ValueError（INVALID_OBSERVATION_WINDOW）。建立時在 _decide_window 開交易前拒絕，歷史無效設定在期滿計算時拒絕。get_observation_window 仍按既有事件讀回已記錄結果，不重算或改寫。

## 驗收證據

基線 c1a860cc83f8b48d0d4d0de10519a4f3fa8f8281，實作及兩份測試 3d6bab3b802daf5733b9a46b9d909242cda2a8f1。Python 3.12.3、pytest 8.3.4。使用合成 Case 快照。[單元案例](../../../tests/full_v1/improvement/test_observation_boundaries.py) 與 [PG 案例](../../../tests/db/full_v1_improvement/test_observation_boundary_persistence.py) 均呼叫正式入口。

| 觸發與驗收 | 原始碼與案例 | 基線 → 修正 | 命令與限制 |
| --- | --- | --- | --- |
| UTC 0001-01-01 至 0001-01-02 | _boundaries、test_reject_before_transaction、test_invalid_historical_plan | window 接受，observations 減法拋出 OverflowError。以 None 作連線直接呼叫 set_observation_window 到達 transaction 並拋出 AttributeError，未實際落庫。修正後三入口明確拒絕 | A，交易前檢查另由 C 驗證持久狀態 |
| 前期午夜轉 UTC 下溢、當期午夜重合 | 同上，Etc/GMT-8 的 0001-01-02 及 Pacific/Apia 的 2011-12-30 | 舊版建立及計算均放行，record_observation 需要可比較且嚴格遞增的時間。修正後皆拒絕 | A |
| 合法最早前期、閏日跨月、紐約春秋轉換 | test_adjacent_local_dates | 前後皆保持當地日期、23 或 25 小時日與起迄歸屬，兩期分母各一 | A、B |
| 拒絕、同版重設、讀回、重播與隔離 | test_reject_then_schedule_and_replay，正式 migration 0010、tenant_transaction、app_role | 預期 DECISION、FACT、operating_insight 筆數由 0/0/0 維持不變，再至 1/0/0、1/1/2，跨交易重播不增，另一租戶不可讀 | C 本機全略過，待同版 hosted PG |
| 獨立審查與 CI | Antigravity2、[repository-validation](../../../.github/workflows/repository-validation.yml) | 以 handoff 鎖定的完整 SHA 與 PR checks 核對 | D 僅靜態檢查，獨審與 CI 由候選流程記錄 |

- A `python -m pytest -q tests/full_v1/improvement/test_observation_boundaries.py --tb=line`。基線加入同檔案例退出 1，6 敗 4 過。修正後退出 0，10 過。
- B `python -m pytest -q tests/full_v1/improvement tests/insight_service_test.py` 退出 0，156 過，無略過。
- C `python -m pytest -q tests/db/full_v1_improvement -rs` 退出 0，缺 ENG02_ADMIN_DATABASE_URL 或 DATABASE_URL，新增 1 項與既有 3 項全略過。由 db-repository-tests 使用隔離 PostgreSQL 16 執行 `pytest tests/db -v`。
- D `python3 scripts/validate_repository.py` 退出 0。未部署、未呼叫供應商或執行外部驗收。

## FV1-IMPROVEMENT-DEV-8 單期與多期共用時區檢查

接續 DEV-7（#163），基線 `a3215d6f3c7ad612d86564442c2e8c22fba763ef`。母卡 FV1-IMPROVEMENT 的單期查詢從 `calculate_observations` 接回，多期仍走上述 InsightService 入口。原卡候選、正式來源與外部驗收不變。

`calculate_periods` 先過濾租戶與店別，再對每個適用時區呼叫 `improvement_metrics.local_cutoffs`。每個當地午夜均須可轉為 UTC，且每對相鄰時刻嚴格遞增。任一時區不合格，整批在計算指標前拋出 `ValueError("invalid observation period or minimum sample")`。沒有適用來源時仍無觀察。合法期間使用原時區的午夜含起不含迄。`observation_window._boundaries` 回推前期後沿用同一檢查，維持 `INVALID_OBSERVATION_WINDOW`，已存結果讀取路徑未改。

### DEV-8 驗收證據

實作與[合成 Case 測試](../../../tests/full_v1/improvement/test_metric_period_boundaries.py)版本 `37eb9f49d28cf7afb0c030f63b2427d029a78dca`。Python 3.12.3、pytest 8.3.4。候選完整 SHA 由 handoff 記錄，交 Antigravity2 同版獨審。

| 觸發與驗收 | 正式入口與測試 | 基線 → 修正 | 命令與限制 |
| --- | --- | --- | --- |
| Apia 2011-12-30 至 31、Etc/GMT-8 的 0001-01-01 午夜 | calculate_observations、test_invalid_period_is_not_an_empty_sample | 兩者均回 empty=true、分母 0 → 均拒絕 | E，合成空快照 |
| 台北有資料但 Apia 跳日、三期中段重合 | calculate_observations、calculate_periods、test_one_invalid_zone_rejects_batch_after_scope_filtering、test_invalid_interior_period_rejects_all_periods | 兩者均放行 → 整批拒絕，異租戶或異店不影響台北分母 1 | E |
| UTC 最早與最晚日期、台北閏日、紐約 23 與 25 小時日 | test_representable_utc_empty_period、test_local_period_and_known_resolution_denominator | 前後皆通過。空期分子為空、分母 0，非空母體 3、已知分母 2、解決 1 | E |
| 建立前與歷史重算、保存與重播 | _boundaries、DEV-7 單元及 PG 案例 | 單元回歸通過，持久化尚未實測 | F、G、H，待同版 db-repository-tests |

- E `python -m pytest -q tests/full_v1/improvement/test_metric_period_boundaries.py --tb=line`。基線加入相同測試退出 1，4 敗 5 過，均缺預期 ValueError。修正後退出 0，9 過。
- F `python -m pytest -q tests/full_v1/improvement tests/insight_service_test.py` 退出 0，165 過，含 E，無略過。
- G `python -m pytest -q tests/db/full_v1_improvement -rs` 退出 0，缺 ENG02_ADMIN_DATABASE_URL 或 DATABASE_URL，4 項全略過。
- H `python3 scripts/validate_repository.py` 退出 0，僅靜態檢查。未執行真實供應商、部署或外部驗收。
