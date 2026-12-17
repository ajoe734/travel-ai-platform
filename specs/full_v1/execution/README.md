# FV1-EXECUTION 進度與驗收對照（部分完成，非完成候選）

基線：`dev` a6a7e83。契約：[work-execution-contract.md](../../../docs/sd/work-execution-contract.md)。

| 驗收項 | 依據與修改位置 | 結果 | 命令／證據 | 未驗項 |
|---|---|---|---|---|
| 分項彙整、部分成功不結案、必要通知未送達不得完成 | `services/execution/policy.py::aggregate_children`；`services/workbench/service.py::advance_execution` 改呼叫同一函式（刪除其重複狀態機） | 通過（純規則） | `pytest tests/full_v1/execution tests/workbench_service_test.py`：全部通過 | 無 PG |
| 停止只阻止未送步驟，已送結果仍查核 | `policy.plan_stop`；`execution_repository.cancel_unsent_task`（條件式單列寫入）；`engine.stop_work` | 純規則通過；DB 測試已寫未執行 | `tests/db/full_v1_execution/test_stop_and_aggregate.py` | 需 PostgreSQL（VM 無 psycopg／PG） |
| UNKNOWN 只查核、PENDING 保留等待、重複亂序事件不重做 | `policy.next_step`、`policy.classify_event` | 純規則通過 | 同上 | 尚未接 inbox 處理路徑 |
| 排程重驗授權與版本 | `policy.revalidate_schedule` | 純規則通過 | 同上 | 尚未接 `full_v1.due_operations` |
| 交還重讀不覆蓋人工成果、舊回覆不可送出 | `policy.plan_return_to_ai`、`policy.may_emit_reply`；接手沿用既有 `full_v1.take_over` | 純規則通過 | 同上 | 尚未接 Case/來源讀取 |

## 仍待（本輪未做，不得視為完成）

1. `services/workbench` 的 `WorkbenchRepository` 仍為記憶體存放；尚未換成 `work_repository`/`execution_repository`，
   「重啟可讀回」未達成。
2. `advance_execution` 仍是簡化 tick（僅共用彙整）；尚未改為 lease/fence + outbox 的耐久 worker 路徑，也未接 FV1-AUTH 的 AuthorizationUse。
3. inbox 事件套用、排程 worker、完成證據驗證與必要通知義務的 DB 接線。
4. 呼叫端搜尋：`advance_execution` 目前只被 `tests/workbench_service_test.py` 呼叫，無正式呼叫端；移除前須先換測試。
