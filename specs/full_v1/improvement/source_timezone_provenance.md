# FV1-IMPROVEMENT-DEV-12 來源時區修訂

母卡 FV1-IMPROVEMENT 從 [單期及跨期查詢](../../../services/insights/improvement_metrics.py) 與 [InsightService](../../../services/insights/service.py) 的 set_observation_window、evaluate_observation_window 接回。沿用[觀察期 v1](observation_window.md) 和[日期邊界](observation_boundaries.md)。原卡候選、正式來源整合及跨模組驗收保留。

基線 dev 為 `5f3d077e3d85fa42559cbf84391e1622bc4a9fb2`。核對 #200（b2f76ee）在 _group_metrics 逐指標建立證據，#199（f51a21a）在 CHANNELS 的 _render 排除主機別名。本次沿用後者對路徑末段的判準，未修改成交回覆。

來源時區由 source_zone 解析。即使可載入，路徑末段不分大小寫等於 localtime 或 posixrules 均拒絕。其他名稱仍交 ZoneInfo 原樣解析，不回退主機設定。calculate_periods 先過濾租戶與店別，再驗證所有適用時區。[觀察期](../../../services/insights/observation_window.py) 建立及重算都驗證，不修補歷史決議。get_observation_window 已記錄結果仍直接讀回。

## 重現與驗收

Python 3.12.3、pytest 9.2.0。[測試](../../../tests/full_v1/improvement/test_source_timezone_provenance.py) 單獨加入基線為 `0ee419f1c05f7c6d2dea15f325d5707f68ac01e4`，修正版為 `106071f47e85980633b23180954b8a902a5e43e0`。最終文件版 SHA 由 handoff 與 PR head 核對。

| 觸發與驗收 | 正式入口與證據 | 基線 → 修正 | 限制 |
| --- | --- | --- | --- |
| 同名有效 TZif | host 將 UTC、Asia/Taipei 分別放在相同八個別名，先核對時差，結束還原 TZPATH 並清除測試鍵快取 | 在兩組 host 下呼叫 phase(dict(PLAN, timezone="localtime"), NOW)，當地迄日 2026-01-03，2026-01-02T18:00:00Z 分別為 OBSERVING、DUE → 兩者均拒絕 | 暫存目錄模擬兩台主機 |
| 單期、跨期、子目錄與大小寫 | A 的 test_reject_loadable_alias，calculate_observations、calculate_periods | 放行 → ValueError（invalid observation period or minimum sample） | 不改既有日期範圍 |
| 建立及歷史評估 | A 的 window、phase、observations 及 test_service_rejects_before_writes | 放行 → ValueError（INVALID_OBSERVATION_WINDOW），建立未開交易，評估只讀決議，append_discussion 和 create_insight 均零呼叫 | 模擬連線及 repository，未驗實體 PG |
| 合法日界、夏令時間、去重與隔離 | B 的 test_observation_boundaries、test_cross_period_order_identity、test_observation_evidence_isolation 及 A 的租戶與店別案例 | 修正版全部通過，範圍外別名在基線與修正版均忽略 | 合成快照 |
| 完整回歸與交審 | B、C、D，Antigravity2 及同版 CI | 本機通過，獨審及 hosted CI 待候選流程記錄 | 未執行真實供應商、部署或母卡外部驗收 |

- A `python -m pytest -q tests/full_v1/improvement/test_source_timezone_provenance.py --tb=line`。基線退出 1，112 項未拋預期錯誤，1 過。修正版退出 0，113 過。
- B `python -m pytest -q tests/full_v1/improvement tests/insight_service_test.py` 退出 0，312 過，另 18 子測試過，無略過。
- C `python3 scripts/validate_repository.py` 退出 0，Repository checks 通過。
- D `rg -n 'ZoneInfo\(|astimezone\(\)|source_zone\(' services/insights` 退出 0，只有 source_zone 建構 ZoneInfo，四處皆走同一入口，無無參數 astimezone。
