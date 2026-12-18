# FV1-IMPROVEMENT-DEV-9 來源快照截止判定

本修訂沿用 [觀察期契約](observation_window.md) 第 3 項，將相同規則套用到單期。基線為 dev `6909ac623ef14dbc2cfeb04ad14ac0a734d963e2`。合併後由母卡 FV1-IMPROVEMENT 在 `calculate_observations` 與 `InsightService.evaluate_observation_window` 接回正式來源驗證。此卡只用合成快照，未操作真實渠道或部署。

## 判定與邊界

`calculate_periods` 依種類、時區分組，按來源 ref 排序。[共用指標產生器](../../../services/insights/improvement_metrics.py) 的 `_group_metrics` 將每期當地截止午夜轉成 UTC，與 `parse_timestamp(updated_at)` 比較。只有成功且嚴格早於截止的來源列入 `coverage.stale_sources`。清單非空時設 `partial=true`、`complete=false`、`empty=false`，即使未取得任何列也不能宣稱該期空白。無過期來源時省略清單，完整性仍受原有缺件與來源狀態約束。

[觀察期入口](../../../services/insights/observation_window.py) 保留到期、範圍、來源清單與可信 now 檢查。晚於截止的快照仍須不晚於 now。共用計算後只加上提案、版本、Work 與期間欄位。既有去重、幣別尺度、指標公式、查詢版本及寫入流程均未變更。

## 重現與驗收

以 Python 3.12 和 db/requirements.txt 的 pytest 8.3.4 執行。下列命令均從 repository 根目錄執行。測試目錄為 `tests/full_v1/improvement`。

| 觸發情境 | 原始碼與測試依據 | 舊版與修正後結果 | 驗證與限制 |
| --- | --- | --- | --- |
| 台北 2026-01-01 至 01-02，ok 快照於 10:00Z 更新，空白或一筆訂單 | [test_same_cutoff](../../../tests/full_v1/improvement/test_snapshot_freshness.py) 比對兩個正式入口的完整結果，另核對提案欄位 | 截止為 01-01 16:00Z。舊單期兩例均誤報完整，跨期已標部分。修後兩者均列 ota 過期，前期仍完整 | A，合成資料 |
| 截止前一秒、相等、後一秒 | 同案例分別使用 +09:00、-05:00、Z，另以 test_same_instant_can_cover_taipei_but_not_utc 核對時區 | 舊版前一秒也誤報，修後只有早於截止者過期。等於與晚於截止兩版均通過 | A、B |
| 多個來源與成本缺件 | test_only_stale_successes_are_listed_alongside_independent_caveats | 僅列 ota、pms，保留失敗、斷線、促銷、樣本不足、缺成本及實際分母 | B，新增回歸 |
| 完整快照測資 | test_improvement_metrics.py 的 OTA 與 test_metric_period_boundaries.py 的 UTC 空白期 | 初次修正後 4 敗、151 過。分離訂單時間與更新時間，UTC 極端日期改用當期截止。兩處原時間均保留為過期負例，原斷言不變 | B |
| 訂單身分、尺度、分子分母、未來快照與綁定 | _unique_rows、_measures、observations 及 test_observation_window.py 等既有案例 | 合成回歸通過，未來快照仍拒絕 | B，持久化待 C |
| 單一判定與同版交審 | observations 已移除重複判定 | 本機靜態檢查通過 | D，同版 CI 與 Antigravity2 獨審待候選流程 |

- A 執行 `python -m pytest tests/full_v1/improvement/test_snapshot_freshness.py -q --tb=short`。將 `fdf50139f3eccefafbd48f0d4253e7aaf1cf7986` 的測試檔套到基線，4 敗、4 過，退出 1。該提交修正後重跑同檔 8 過，退出 0。
- B 在 `df77fbc673ffdc3837621bb85064e8ea2c3732f0` 執行 `python -m pytest tests/full_v1/improvement tests/insight_service_test.py -q`，176 過，退出 0。
- C 執行 `python -m pytest tests/db/full_v1_improvement tests/db/test_insight_workflow.py -q -rs`，退出 0，12 項全略過。未設定 ENG02_ADMIN_DATABASE_URL 或 DATABASE_URL，須由 hosted PostgreSQL 驗證。
- D 在 B 版本執行 `python3 scripts/validate_repository.py`，退出 0。最終文件提交的完整 SHA、PR 與同版結果以本卡 handoff 和 CI 紀錄為準。
