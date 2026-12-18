# FV1-IMPROVEMENT-DEV-13 觀察期來源配對驗證

母卡 FV1-IMPROVEMENT 從 [InsightService.set_observation_window](../../../services/insights/service.py) 接回。沿用[觀察期 v1](observation_window.md) 的決議格式與版本規則。正式渠道、持久 Work 整合及外部驗收仍由母卡負責，本次不改寫歷史決議。

## 來源契約

服務先呼叫 [window](../../../services/insights/observation_window.py)，通過後才由 _decide_window 開交易。外層接受非空來源清單等可迭代輸入，排除映射、集合與字串。每筆須為有序二元素序列，例如既有 Python tuple 或決議中的 list。依 [Source](../../../services/insights/improvement_metrics.py) 檢查 kind 為 case、order、work 之一，ref 須為非空白字串並保留原值。重複配對整批拒絕。合法配對依 kind、ref 排序後輸出二元素清單，換序重播沿用原決議。

## 驗收紀錄

基線 `a2cd792fda59acfdd24e69e149a5fbae82159a39`，實作與[同一組測試](../../../tests/full_v1/improvement/test_observation_source_keys.py) 為 `93c05e73f68049cef4dc64c69f3e73f7867f7edc`。使用 Python 3.12、pytest 8.3.4。僅模擬連線及 repository，保留正式服務的驗證、決議比較與事件組裝。

| 觸發情境 | 位置與案例 | 基線 → 實作 |
| --- | --- | --- |
| 台北 2026-01-02 至 01-03，傳入 `[{"order":"ignored","ota":"ignored"}]` | window、test_invalid_before_transaction 的 mapping-pair | 舊版 tuple(key) 取鍵，服務探針回傳 `[["order","ota"]]`，交易及 append_discussion 各呼叫一次。新版回報 INVALID_OBSERVATION_WINDOW，兩者皆零次 |
| 映射、無序集合、錯誤長度、不可迭代、欄位錯誤、重複或後段異常 | window、test_invalid_before_transaction | 舊版可能誤收、洩漏 TypeError 或解包錯誤，集合結果取決於迭代順序。新版一律以相同 ValueError 拒絕，沒有交易或 repository 呼叫 |
| 混合 list 與 tuple、同類不同 ref、換序重播 | _decide_window、test_sorted_decision_replays_once | 前後均按兩欄排序，兩次呼叫僅追加一筆 DECISION |
| 改善分析與既有觀察期回歸 | 下列完整目錄及儲存庫檢查 | 基線與實作均通過，無跳過 |

- `python3 -m pytest -q tests/full_v1/improvement/test_observation_source_keys.py --tb=line` 在基線加入測試後為 12 敗、10 過，退出 1。修正後 22 過，退出 0。
- `python3 -m pytest -q tests/full_v1/improvement` 基線原測試 294 過，修正後 316 過。兩版 `python3 scripts/validate_repository.py` 皆通過，以上均退出 0。
- 本機未執行 PostgreSQL、真實供應商或部署。最終文件提交的候選 SHA、Antigravity2 獨審及 hosted CI 以本卡 handoff 與 PR 同版紀錄為準。
