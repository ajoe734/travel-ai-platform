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
