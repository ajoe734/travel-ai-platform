# ENG-06：商家工作台接真實工作狀態

版本：v1，2026-11-27 新增。依 [backlog ENG-06](../../docs/collaboration/backlog.md#eng-06商家工作台接真實工作狀態) 產出，
讀取順序見 [AI_COLLABORATION_GUIDE.md §1](../../AI_COLLABORATION_GUIDE.md)：先讀
`docs/sd/work-execution-contract.md`、`docs/sd/authorization-and-approval.md`、
[ENG-01 domain 契約](../domain/README.md)、[UX 2.1 原型核對](../../docs/verification/prototype-audit.md)，
再讀本目錄。

## 這個目錄回答什麼問題

[UX 2.1 原型](../../prototypes/merchant-assistant/ux-v2.1/index.html) 已驗證商家互動的語氣與流程（討論 → 補素材 → 審閱 →
核准 → 查看渠道結果），但其「後端」是瀏覽器 `localStorage` 加 `setTimeout` 模擬（詳見
[prototype-audit.md §6](../../docs/verification/prototype-audit.md)）。本目錄把同一組互動接上
[ENG-01 的 Work／DecisionRequest／ExecutionTask 契約](../domain/README.md) 與
[ENG-04 的 connector mock](../connector/README.md)，產出：

1. `service-revision.schema.json`：商家「新增／調整服務」提案的結構化欄位契約（名稱、內容、價格、時長、容量、
   時段、現場接待、渠道、素材與用途確認），一旦完整即成為一個 `DecisionRequest.display_payload`
   （`specs/domain/decision-request.schema.json`）。
2. `../../services/workbench/`：`WorkbenchService`，實作商家工作清單、補資料、決策卡、執行進度、完成證據，
   詳見 [api-contract.md](api-contract.md)。
3. `../../prototypes/merchant-assistant/workbench/index.html`：取代 UX 2.1 的
   `localStorage`／`setTimeout` 假後端，改為呼叫 `api-contract.md` 定義的端點；沒有伺服器可啟動時，
   以 `tests/workbench_frontend_test.cjs` 的 `fetch` mock 驗證同一組前端邏輯。

## 範圍界線（FV1-EXECUTION 更新）

- **持久化**：`services/workbench/repository.py` 已改為 `PostgresWorkbenchRepository`（讀寫 PostgreSQL `work`、`work_event`、`decision_request`、`approval_record`、`execution_authorization`、`authorization_use`、`execution_task`、`execution_attempt`、`execution_attempt_observation`、`completion_evidence`、`escalation`、`outbox_event`、`inbox_event`），已完全移除 `__getattr__` 動態相容轉接與測試替身匯入。`WorkbenchService` 無論正式或測試環境皆強制要求明確注入 `repository`，省略或傳入 `None` 會立即拋出 `TypeError`。
- **授權引擎**：`request_decision_with_nonce` 與 `submit_decision` 支援直接走 `services/authorization/`（`ApprovalRecord`、`ExecutionAuthorization`、`AuthorizationUse` 及派送前 `mark_dispatched` 重查）。
- **耐久執行**：原簡化 `advance_execution()` 已移除，改由 `WorkbenchService.run_worker_tick()` 委派 `services/execution/worker.py::ExecutionWorker` 與 `services/execution/engine.py`，使用短交易（外部 I/O 不佔用 DB 交易）、lease/fence 競爭控制與 `outbox_event`。
- **內容 hash**：工作台直接使用 `services/authorization/canonical_json.py`；其 `canonicalization_version` 是 `travel-canonical-json-v1`，hash 輸入使用 `travel-approval-v1` 前綴。
- **完整執行驗收紀錄**：見 [../full_v1/execution/README.md](../full_v1/execution/README.md)。

## 目錄結構

| 路徑 | 內容 |
|---|---|
| `service-revision.schema.json` | 商家服務改版提案的機器可讀契約；`$ref` 共用 `specs/domain/common/money.schema.json` |
| `api-contract.md` | `WorkbenchService` 方法對應的假定 REST 端點、請求/回應形狀與錯誤碼 |
| `acceptance-trace.md` | backlog ENG-06 驗收項目、對應程式/測試與結果的交付對照表 |

## 如何驗證

```bash
python3 -m unittest tests.workbench_service_test -v
node tests/workbench_frontend_test.cjs
```

第一個指令驗證 `services/workbench/*` 對 ENG-01 契約的正確性（jsonschema 4.10.3，已安裝）；第二個指令以
Node `vm` 執行 `prototypes/merchant-assistant/workbench/index.html` 的內嵌腳本，驗證前端不再需要
`localStorage`／`setTimeout` 即可正確呈現待決、核對中與完成狀態。兩者皆不啟動資料庫、瀏覽器或外部
connector；`scripts/validate_repository.py` 的既有檢查（原檔完整性、文件連結、原型 JS 語法）維持不變。
