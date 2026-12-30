# ENG-06 驗收對照表

依 [AI_COLLABORATION_GUIDE.md §0.7](../../AI_COLLABORATION_GUIDE.md) 的交接格式，逐項列出
[backlog ENG-06](../../docs/collaboration/backlog.md#eng-06商家工作台接真實工作狀態) 的「產出」與「驗收」，對照本次
實際檔案、測試命令與結果。此表是這個候選的 handoff 證據來源；handoff 摘要只引用它，不重複貼全部內容。

執行環境：本機 Python 3.12（`jsonschema` 4.10.3，已安裝，未另行引入新依賴）、Node `v24.22.3`。未啟動資料庫、
瀏覽器或外部 connector（連接器用的是 ENG-04 既有 `OtaDelayedPublicationMock`，非真實渠道）。

## 產出對照

| 產出（backlog 原文） | 原始碼依據與修改位置 | 驗證 |
|---|---|---|
| 商家工作清單 | `services/workbench/service.py::get_home_view` | `tests.workbench_service_test.RefreshResumesWork` |
| 補資料 | `services/workbench/service.py::submit_missing_input`；`specs/workbench/service-revision.schema.json` 的 `asset_ref`/`asset_waived`/`rights_confirmed` 完整性規則 | `tests.workbench_service_test.DecisionLifecycleGuards.test_submitting_input_while_already_waiting_on_decision_is_rejected` 等 |
| 決策卡 | `services/workbench/service.py::request_decision`/`submit_decision`；`specs/domain/decision-request.schema.json`（ENG-01，未改動） | `tests.workbench_service_test.DecisionLifecycleGuards`、`ProposalPreservesVerbatimContent` |
| 執行進度 | `services/workbench/service.py::run_worker_tick`/`get_work_status` 委派 `services/execution/worker.py::ExecutionWorker`；`specs/domain/execution-task.schema.json`（ENG-01，未改動）；`connectors/mocks/ota_delayed_publication.py`（ENG-04，未改動） | `tests.workbench_service_test.PendingNeverShownAsSuccess`、`PartialResultsAreHonest` |
| 完成證據 | `services/execution/worker.py::ExecutionWorker._commit_observation`（`Succeeded`→`CompletionEvidence`）；`specs/domain/work.schema.json#/$defs/CompletionEvidence`（ENG-01，未改動） | `tests.workbench_service_test.StoredEntitiesMatchDomainSchemas` |
| 沿用 UX 2.1 可驗證互動，補 Work 模型，不照搬 localStorage／timer | `prototypes/merchant-assistant/workbench/index.html`（新檔，`ux-v2.1/index.html` 原檔未改動）；對照見 `docs/verification/prototype-audit.md` §6.1、§9 | `tests/workbench_frontend_test.cjs`；`node tests/prototype-regression.cjs` 仍對原 UX 2.1 檔案 18/18 通過（未受影響） |

## 驗收對照

| 驗收項（backlog 原文） | 原始碼依據 | 命令、結果 | 未驗項與具體限制 |
|---|---|---|---|
| 後端仍 pending 時首頁不顯示已成功 | `services/workbench/service.py` 的 `_CHANNEL_DISPLAY_STATE`（只有 `ExecutionTask.status=DONE` 才顯示 `live`）；前端 `renderWorkStatus`/`channelLine` 同一套映射 | `python3 -m unittest tests.workbench_service_test.PendingNeverShownAsSuccess -v` → 3 tests OK；`node tests/workbench_frontend_test.cjs` → `Pending status never renders as live until a terminal readback lands` PASS | 僅驗證應用層狀態映射；真正的渠道審核 SLA、webhook 到達延遲是 ENG-04/09 範圍 |
| 刷新可恢復工作 | `services/workbench/repository.py`（狀態只存在伺服器端記憶體，前端不寫 `localStorage`）；前端 `let homeItems` 無任何持久化語句 | `python3 -m unittest tests.workbench_service_test.RefreshResumesWork -v` → 2 tests OK；`node tests/workbench_frontend_test.cjs` → `A second page load resumes the same work from the server, no localStorage` PASS | 這裡的「刷新」是重新建立一個綁同一份 store 的 `WorkbenchService`／重跑前端腳本，模擬同一後端被重新讀取；沒有真實瀏覽器 reload 或伺服器重啟，兩者的差異留給 ENG-02（真正持久化）驗收 |
| 模型解析出的內容可核對且不被固定範例覆蓋 | `services/workbench/service.py::propose_service_revision` 強制 `fields['content'] == merchant_text`；`display_payload` 直接是商家送入的 `draft`，不經任何改寫 | `python3 -m unittest tests.workbench_service_test.ProposalPreservesVerbatimContent -v` → 2 tests OK；`node tests/workbench_frontend_test.cjs` → `Merchant's own text is shown verbatim, not a canned example` PASS | 本服務不做任何自然語言「解析」——結構化欄位（價格/時長/容量等）由呼叫端（未來的 NLU 層或商家表單）提供並與 `content` 一起送入；本輪只保證伺服器與前端都不會拿固定範例覆蓋它，解析正確性本身不在 ENG-06 範圍 |
| 容量等不合法值在前後端都被拒絕 | 後端：`services/workbench/service.py::_validate_bounds` 以 `specs/workbench/service-revision.schema.json`（`capacity` 1–8、`duration_minutes` 15–300）+ Python 層價格 ≥ 1 檢查；前端：`validateProposal()` 同一組邊界，送出前即擋下 | `python3 -m unittest tests.workbench_service_test.InvalidFieldsRejectedByBackend -v` → 5 tests OK；`node tests/workbench_frontend_test.cjs` → `Zero/over-cap capacity is rejected client-side...` 與 `A hostile client bypassing the form...` 均 PASS（後者是對 `FakeWorkbenchServer` 這個測試替身直接打 `fetch`，證明替身複製了同一組邊界；真正後端獨立擋下的證據是左欄 `InvalidFieldsRejectedByBackend` 對 `services/workbench/service.py` 本身的呼叫，不是這個前端替身測試） | 容量上限 8 人是沿用原型的示範資源設定，不是正式庫存規則（見 schema 檔內註記）；正式容量/庫存檢查是 ENG-02 資源表範圍 |
| 正常工作不用商家逐步按執行按鈕 | `services/workbench/service.py::run_worker_tick` 僅供 worker。測試由模擬渠道的 `advance_review` 提供外部審核結果（原 `advance_execution` 已於 FV1-EXECUTION 移除）；`specs/workbench/api-contract.md` 的「執行及進度」一節；前端完全不提供渠道層級的「執行」按鈕 | `python3 -m unittest tests.workbench_service_test.NormalFlowNeedsNoPerStepExecuteButton -v` → 1 test OK；`node tests/workbench_frontend_test.cjs` → `Approving never renders a per-channel execute button` PASS | 本輪「worker」由 `ExecutionWorker` 透過短交易、lease/fence 與 outbox 執行，正式排程器觸發頻率依部署設定 |

## 自檢發現並修正的缺陷（實作中自測，非外部 review）

| 觸發情境 | 原始碼位置 | 修正前 → 修正後 | 驗證 |
|---|---|---|---|
| 商家已補齊素材（或選擇不提供英文版）後，尚未呼叫 `request_decision` 前查詢首頁 | `services/workbench/service.py::submit_missing_input`/`get_home_view` | 修正前：`work["waiting_input"]["missing_fields"] = _missing_fields(draft) or work["waiting_input"]["missing_fields"]` 在已補齊（`_missing_fields` 回空陣列）時因 `[] or X` 取到舊值，首頁會持續顯示「需要你提供素材」，即使商家已處理；修正後：該欄位只在仍有缺項時更新（滿足 `work.schema.json` 的 `missing_fields minItems:1`），`get_home_view` 改為即時用 `_missing_fields(draft)` 重新計算顯示值，不信任可能過期的快取欄位 | `python3 -m unittest tests.workbench_service_test.HomeViewReflectsActualMissingFields -v` → 2 tests OK（分別覆蓋「一次補齊」與「先補素材、後補用途確認」兩種到達完整的路徑） |

## R1 review reopen 逐項修復（Antigravity，候選 `d3aa041010e6`）

Reviewer 在 `d3aa041010e6` 上以 `reopen` 退回 F1–F5，逐項記錄原始碼依據、舊版重現與修正版結果；新
candidate SHA 見下方「交叉核對命令」後的 commit。

| Finding | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令與證據 | 未驗項 |
|---|---|---|---|---|
| F1(a) 跨租戶 case_id | `services/workbench/service.py::propose_service_revision`：新增 `case_id['tenant_id']==tenant_id` 檢查，否則 `CrossTenantReferenceRejectedError` | 舊版：對 `d3aa041010e6` 執行 `TenantAndApprovalTimingGuards.test_proposing_against_another_tenants_case_id_is_rejected` 失敗（`CrossTenantReferenceRejectedError not raised`，TENANT_A 成功建立引用 TENANT_B case_id 的 Work）；修正版：同測試通過 | `python3 -m unittest tests.workbench_service_test.TenantAndApprovalTimingGuards -v`（舊版跑法：`git show d3aa041:services/workbench/service.py` 暫代目前檔案再跑，見下方指令區塊） | — |
| F1(b) 過期決策仍可核准 | `services/workbench/service.py::submit_decision`：新增 `_parse_timestamp(now) >= _parse_timestamp(decision['expires_at'])` 檢查，否則 `DecisionNotPendingError`（error-codes.json 既有語意已含「過期」） | 舊版：`test_approving_an_expired_decision_is_rejected_not_run_into_running` 失敗（過期決策仍被核准進入 `RUNNING`）；修正版：通過，Work 停留 `WAITING_DECISION` | 同上 `TenantAndApprovalTimingGuards` | — |
| F2(a)/(b) advance_execution 狀態防呆與終態不可變 | `services/workbench/service.py::advance_execution` 開頭新增 `work["status"] not in ("RUNNING","WAITING_EXTERNAL")` 一併擋下兩種情境：非執行期狀態呼叫、終態重複 tick | 舊版：`ExecutionPhaseGuards` 4 個案例中 3 個因缺 GROUP task 丟出未捕獲 `StopIteration`（而非預期的 `WorkPhaseMismatchError`），第 4 個（終態重跑）`completed_at`/`revision` 被覆寫；修正版：4 個全部通過，终態 `completed_at`＝`rev` 不變 | `python3 -m unittest tests.workbench_service_test.ExecutionPhaseGuards -v` | 本服務沒有持久 lease/fence（ENG-02/05 範圍），此檢查只擋狀態不符，不處理多 worker 併發 |
| F3(a) 補資料權利狀態污染 | `services/workbench/service.py::submit_missing_input`：換 `asset_ref` 時不再沿用舊 `rights_confirmed`（改為 `bool(rights_confirmed)`），並拒絕空字串 `asset_ref` 與 `asset_ref`+`asset_waived` 同時提供 | 舊版：`test_replacing_the_asset_resets_rights_confirmation` 失敗（新素材仍顯示 `missing_fields=[]`，未重新要求授權確認）；`test_empty_asset_ref_is_rejected`／`test_asset_ref_and_asset_waived_together_is_rejected` 均未拋錯；修正版：3 個全部通過 | `python3 -m unittest tests.workbench_service_test.RightsConfirmationIsPerAsset -v` | — |
| F3(b) 前端補資料卡誤導至死路 | `prototypes/merchant-assistant/workbench/index.html::renderMissingInput`：依 `missing_fields` 內容分三支（缺素材／缺授權確認／已齊），缺授權確認時改渲染新的 `confirm-rights` 按鈕；`handle()` 新增 `confirm-rights` 分支呼叫 `/input` 帶 `rights_confirmed:true` | 舊版：`FakeWorkbenchServer` 不曾模擬「素材已給、授權未確認」這個 `missing_fields=['rights_confirmed']` 狀態（一律回 `[]`），測試替身本身就無法重現；已先補強替身後，再對照舊版前端跑同一案例失敗（`offersConfirmNotDeadEnd:false`，渲染出 `request-decision` 導向 422 死路）；修正版：通過 | `node tests/workbench_frontend_test.cjs` → `An asset that still needs rights confirmation offers a confirm button, not a dead-end request-decision` PASS | 未驗證真實瀏覽器點擊，只有 Node vm 核對渲染出的 `data-act` 與呼叫路徑 |
| F4(a) 前端錯誤被後續 refresh() 清空 | `index.html::refresh()` 移除其中的 `setError('')`；`handle()` 開頭改為在嘗試新動作時才 `setError('')` | 舊版：核准卡片用錯誤 hash 觸發 `AUTHORIZATION_STALE` 後，`catch` 設完錯誤訊息緊接著呼叫的 `refresh()` 會把訊息立刻清空（`errorSurvivesRefresh:false`）；修正版：錯誤訊息在下一次動作前持續顯示，下一動作開始時才清除 | `node tests/workbench_frontend_test.cjs` → `An error banner survives the refresh() that follows it, and clears when a new action starts` PASS | — |
| F4(b) PARTIAL 未完成原因雙重跳脫 | `index.html::renderWorkStatus` 的 `PARTIAL` 分支移除對已逐項 `esc()` 過的 `incomplete` 字串的外層再 `esc()` | 舊版：含單引號的拒絕原因會被轉成 `&amp;#39;`（雙重編碼）；修正版：只編碼一次 | `node tests/workbench_frontend_test.cjs` → `Incomplete-item reasons are escaped once, not double-encoded` PASS | 本測試的拒絕原因是 `FakeWorkbenchServer` 固定文字 `channel rejected`，不含單引號；驗證邏輯改為斷言輸出不含 `&amp;#39;`/`&amp;quot;` 這組雙重編碼特徵，而非真的送入含引號的原因文字（連接器的 `fail_reason` 內容不在本服務控制範圍） |
| F4(c) 遺失 objective、COMPLETED 未呈顯完成證據、WAITING_EXTERNAL 未區分 RESULT_UNKNOWN/KNOWN_PENDING | `index.html::renderWorkStatus` 改接收整個 `item`（含 `objective`）而非只有 `work_status`；`render()` 呼叫改為 `renderWorkStatus(item)`；`COMPLETED` 分支加上 `completion_record.completed_at` 文字；一般等待分支依 `waiting_external.waiting_reason` 顯示不同文字 | 舊版：三者皆無——`renderWorkStatus(ws)` 從未拿到 `item.objective`；`COMPLETED` 卡片只有渠道徽章；`RESULT_UNKNOWN`／`KNOWN_PENDING` 一律顯示同一句「核對中」；修正版：三者皆通過 | `node tests/workbench_frontend_test.cjs` → `A completed work shows its objective and completion evidence, a WAITING_EXTERNAL result-unknown is distinguished from known-pending` PASS | 完成證據目前只顯示 `completed_at`；逐渠道 `CompletionEvidence.external_ref`/`observed_at` 的完整呈現留給正式 HTTP 層落地後再擴充 UI |
| F5(a) 契約漂移：request-decision 缺 `expires_at` | `index.html::handle()` 的 `request-decision` 分支新增 `expires_at`（`Date.now()+24h` 的 ISO 字串）送入請求體，符合 `specs/workbench/api-contract.md` 的 `{tenant_id, expires_at}` | 舊版：前端從未送 `expires_at`；`tests/workbench_frontend_test.cjs` 的 `FakeWorkbenchServer.requestDecision` 補強為「缺 `expires_at` 即拋 422」後，對舊版前端重跑確實拋錯（`status_seen:"WAITING_INPUT"`，卡在原狀態）；修正版：通過，進到 `WAITING_DECISION` | `node tests/workbench_frontend_test.cjs` → `request-decision sends expires_at per specs/workbench/api-contract.md` PASS | 前端用 `Date.now()+24h` 當示範到期時間；正式到期政策（例如依商家角色/渠道不同）是呼叫端（未來 HTTP 層）決定，不是本次修正範圍 |
| F5(b) 驗收文件措辭與實際測試不符 | `specs/workbench/acceptance-trace.md` 本檔：改正上方「驗收對照」表「容量等不合法值在前後端都被拒絕」與「正常工作不用商家逐步按執行按鈕」兩列的描述，不再把 `FakeWorkbenchServer` 測試替身的結果說成「後端獨立擋下」，並把 `data-act` 白名單敘述改為對照 `workbench_frontend_test.cjs` 實際斷言（`hasExecuteButton`/`onlyKnownActs` 各自檢查什麼） | 舊版：措辭如 R1 finding 引用；修正版：見上方對應列 | 本檔 diff 本身 | 純文件修正，無可執行命令 |

## 交叉核對命令（修正 F1–F5 後）

```bash
$ python3 -m unittest tests.workbench_service_test -v
...
Ran 31 tests in 3.0s
OK

$ node tests/workbench_frontend_test.cjs
...
{"checks": 11, "passed": 11, "failed": 0}
(exit code 0)

$ python3 -m unittest tests.domain_contract_test tests.connector_contract_test -v
...
Ran 54 tests
OK

$ node tests/prototype-regression.cjs
...
{"checks": 18, "passed": 18, "failed": 0, "observations": [...]}
(exit code 0; UX 2.1 原檔未改動，既有兩項 documented_limitation 不受影響)

$ python3 scripts/validate_repository.py
Repository checks: passed
Original files verified: 12
Local documentation links checked: 211
JavaScript scripts checked: 4
```

舊版重現方式（F1/F2/F3a，Python 側）：暫時以 `git show d3aa041:services/workbench/service.py` 的內容取代
目前檔案後，單獨跑 `tests.workbench_service_test.TenantAndApprovalTimingGuards`／`ExecutionPhaseGuards`／
`RightsConfirmationIsPerAsset`，確認全部失敗（3 個失敗＋3 個 `StopIteration` error），再還原修正版重跑確認
全部通過；兩次執行之間未 reset 工作樹，只替換單一檔案內容後再還原。前端側（F3b/F5a）同理以
`git show d3aa041:prototypes/merchant-assistant/workbench/index.html` 暫代，確認對已補強的 `FakeWorkbenchServer`
测试替身失敗後還原。

## 候選同步紀錄：與 dev 合併（ENG-02 落地後）

PR #8 於 2026-11-26 交接審查後，`dev` 併入 ENG-02（#7，`06de29d`：可執行 DB baseline、repository
層、多租戶 RLS），導致 `claude/eng-06`（原候選 `d3aa041`）與 `origin/dev` 產生衝突
（`mergeStateStatus=DIRTY`，`mergeable=CONFLICTING`）。無任何 review 已核准此候選
（`reviewDecision` 為空、`reviews: []`），故依指引在本 task worktree 以
`git merge origin/dev` 同步，非 rebase/force-push。

| 項目 | 內容 |
|---|---|
| 衝突檔案 | `specs/domain/error-codes.json`（唯一衝突）：ENG-06 與 ENG-02 各自在同一陣列尾端新增錯誤碼。解法：兩邊都保留——ENG-06 的 `INVALID_SERVICE_REVISION_FIELD`／`MISSING_REQUIRED_INPUT`／`DECISION_NOT_PENDING`／`DECISION_OPTION_UNKNOWN`／`WORK_NOT_FOUND`／`WORK_PHASE_MISMATCH`，加上 ENG-02 的 `IMMUTABLE_RECORD`。合併後 19 碼無重複（`python3 -c` 核對 `len(codes)==len(set(codes))==19`）。 |
| 非衝突變更 | `db/`、`tests/db/`、`.github/workflows/repository-validation.yml`（新增 `db-migration-lifecycle` job）為 ENG-02 新增，與 `services/workbench/`、`prototypes/merchant-assistant/workbench/` 無交集；ENG-06 的 in-memory `services/workbench/repository.py` 未被要求改接 ENG-02 的 `db/repository/`（整合驗收仍待 ENG-05，見下方「未驗項」）。 |
| 新 candidate SHA | `c67b4a2`（merge commit，base 為 `d3aa041` + `origin/dev@06de29d`），已 push 到 `origin/claude/eng-06`（非 force push） |
| 回歸結果 | 下列「交叉核對命令」已在合併後的工作樹重跑：22/22、6/6、54/54、18/18 不變；`validate_repository.py` 仍 passed，`Local documentation links checked` 由 196 增至 211（dev 新增 `db/README.md` 等文件連結，非 ENG-06 範圍變動） |
| 未執行 | `.github/workflows/repository-validation.yml` 新增的 `db-migration-lifecycle` job 需要 PostgreSQL service container；本 VM 限制不可啟動 DB/Docker，僅能交由 hosted CI 執行並讀結果，不在本機宣稱通過 |

## 未驗項總覽（不重複上表逐項備註）

- 沒有啟動 PostgreSQL／Docker／瀏覽器（VM 限制）；`services/workbench/repository.py` 的持久層語意與
  `prototypes/merchant-assistant/workbench/index.html` 的真實瀏覽器互動（鍵盤、螢幕閱讀器、檔案上傳）
  未經實測，僅有 Node `vm` 的 headless 核對。
- 沒有真正的 HTTP 伺服器把 `specs/workbench/api-contract.md` 的端點接到 `services/workbench/service.py`；
  `tests/workbench_frontend_test.cjs` 的 `FakeWorkbenchServer` 是測試替身，不是產品會出貨的第二套實作。
- `AuthorizationUse`／跨 Work 政策重用（ENG-03 的 `services/authorization`）尚未與本服務整合；本服務核准路徑
  直接消費自己的 `DecisionRequest`，未來接上 ENG-03 時需要再核對兩者的 `tenant_id`/`revision` 語意是否一致。
- 工作台已不再保留 `services/workbench/canonical_json.py` 轉呼叫；跨語言相容性仍須以 SD-A-09 的共同測例驗證。

## FV1-RETIRE-DUPLICATES-DEV-2：移除 canonical JSON 重複轉呼叫

本開發卡接回母卡 `FV1-RETIRE-DUPLICATES`，以 `origin/dev@15a63fa28f13e6a966e294040fa0374c40989754`
為 parent，比對草稿歷史 `codex/fv1-retire-duplicates-draft@5091fcd75d7e45545730a075830262c109e36936`
及 `.artifacts/task-drafts/convergence@d2a406af`。只移入已核實的 workbench canonical JSON
轉呼叫清除，保留既有 #561 素材修正；沒有移入草稿中 `services/conversations/knowledge.py` 等無關差異。
本輪 R1 退修原候選為 `aef792e760742e27c96d1ee448145ef73368533a`（Antigravity2）。

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、結果與證據位置 | 未驗項與具體限制 |
|---|---|---|---|---|
| F1／保留既有歷史驗證證據 | `specs/full_v1/execution/README.md:11`；只把舊轉呼叫路徑改為 `services/authorization/canonical_json.py` 與版本常數說明 | R1 發現 `aef792e7` 刪除了既有 `tests/full_v1_application_views/test_work_view_consistency.py`、`38 passed, 2 subtests` 歷史收據；修正版已按 `origin/dev@15a63fa2` 與 `5091fcd7` 還原，未改寫其餘歷史敘述 | `git show origin/dev:specs/full_v1/execution/README.md` 與 `git show 5091fcd7:specs/full_v1/execution/README.md` 對照第 11 列；修正版列出同一命令與筆數 | PostgreSQL 項仍待 hosted `db-repository-tests`，不是歷史收據缺失 |
| F2／正式呼叫端、舊入口移除與完整反向搜尋 | 正式入口為 `services/workbench/service.py:16` 的 `from services.authorization import canonical_json`；`_request_decision_impl` 的 DecisionRequest `canonicalization_version`／`payload_hash`（第 266、298、299 列）；`submit_decision` 的 GROUP／ACTION `request_hash`（第 365、394 列）。更新引用為 `specs/full_v1/execution/README.md:11`、`specs/workbench/README.md:31`、本表及 `tests/workbench_service_test.py`、`tests/db/full_v1_execution/test_workbench_persistence_and_auth.py` | `services/workbench/canonical_json.py` 已刪除，且 `CanonicalSnapshotBindings.test_retired_workbench_canonical_json_module_cannot_be_imported` 對正式 Python import 取得 `ModuleNotFoundError`。全倉現行路徑反向搜尋實際命中為：`services/authorization/{service,repository,policy}.py` 的合法授權模組相對 import；`tests/workbench_service_test.py` 的預期拒絕 import；歷史 ADR 0006、本文與 `db/README.md` 的文字；及非工作台 DB 測試／fixture 的獨立 `sha256_hex` helpers。無現行 workbench 轉呼叫或 `canonical_bytes` 命中。 | `rg -n --hidden -g '!originals/**' -g '!.git/**' -e 'from \\. import.*canonical_json' -e 'workbench/canonical_json' -e 'canonical_bytes' -e 'services\\.workbench\\.canonical_json' -e 'from \\.canonical_json' -e 'decision_payload_hash' -e 'sha256_hex' .` → exit 0（上述實際命中）；`rg -n 'canonical_json|CANONICALIZATION_VERSION|payload_hash'` 於正式入口與更新引用 → exit 0 | 反向搜尋不等同跨語言認證；SD-A-09 共同測例仍為既有外部驗收 |
| F2／相同輸入快照相同，內容或版本改變仍拒絕舊批准 | `tests/workbench_service_test.py::CanonicalSnapshotBindings` 直接呼叫正式 `WorkbenchService.submit_decision`；`tests/db/full_v1_execution/test_workbench_persistence_and_auth.py::test_workbench_restart_persistence_fv1_auth_and_io_outside_tx` | 新增三個最小回歸：合法 hash、舊 `if_match_revision` 拋 `AuthorizationStaleError`；client 修改 `display_payload` 後以 `canonical_json.payload_hash` 得到新 hash 仍拋同錯；兩案皆確認 Work=`WAITING_DECISION`、Decision=`PENDING`、0 tasks。另確認退役模組不可匯入。PG 重啟讀回另新增 `group_task['request_hash'] == persisted_decision['payload_hash']`。 | `python3 -m unittest tests.workbench_service_test.CanonicalSnapshotBindings -v` → exit 0，4 tests OK；`python3 -m unittest tests.workbench_service_test -v` → exit 0，43 tests OK；`python3 -m pytest tests/db/full_v1_execution/test_workbench_persistence_and_auth.py --collect-only -q` → exit 4（本機缺 `psycopg`，載入 `tests/db/conftest.py` 前停止）。PG 真正重啟測試亦受 VM 禁止啟動 PostgreSQL 限制，待 hosted `db-repository-tests`。 | In-memory 回歸驗證正式 service 邊界但不取代 PostgreSQL；PG assertion 已加入但本機未執行，具體限制為缺 `psycopg` 與禁止啟動 PostgreSQL |
| 驗收 #4／`origin/dev@15a63fa2` 與修正版的同輸入輸出不變 | 相同固定 tenant、case、actor、merchant text、fields、時間與 5 個固定 UUID，走 `WorkbenchService -> request_decision -> submit_decision -> GROUP task`；UUID 固定以排除隨機 ID 差異 | `origin/dev@15a63fa2`：`payload_hash=request_hash=1214762985da91c53bddd81c8fbf9403303ba6c0e93aa596d87f2551b4bd6a85`，`canonicalization_version=travel-canonical-json-v1`；修正版輸出完全相同 | `git archive origin/dev` 至暫存目錄並以同一 Python probe 執行舊版，再於修正版執行同一 probe → 兩者 exit 0；probe 的原始輸出如左，執行於本卡 worktree | Probe 使用 `InMemoryWorkbenchRepository` 只比較 encoder/binding 結果；耐久重啟仍由 hosted PG job 覆蓋 |

## FV1-RETIRE-DUPLICATES-DEV-16：移除工作台模擬渠道審核入口並遷移測試呼叫與契約

本開發卡接回母卡 `FV1-RETIRE-DUPLICATES`，以 `origin/dev@f147919b6d83789cbd9f82df484257006722fc6c`
為基線。先逐段比對 `34f1a2bb59c7d7f59e66447eb99edee2ac3abbc3`、`8f765e92`、`dc42c64a` 與 `ffbe9834`：
提交 `6940c32d` 僅取入 `34f1a2bb` 之工作台 9 檔差異並保留原作者 `ajoe734`（`Original-LLM-Agent: Codex`），
未套用 `8f765e92` 的排程／`run_publications`、`dc42c64a` 的混合發布批次或 `ffbe9834` 的跨卡文件；
商家 DEV-4（`7ed8f597`）已處理授權替身，未重套。接續提交將六份測試改為讀回原持久化 `ACTION` 任務之
`publication.update` 操作鍵並補齊回歸斷言。本表不寫入退役符號原字面，以避免污染現行契約與反向搜尋。

### 刪改檔案清單（共 9 檔，符合 `write_scopes`）

- 刪除方法：`services/workbench/service.py` 移除原第 980 行工作台模擬渠道審核轉接方法及其註解，未新增任何替身入口或轉接層；保留既有 `run_worker_tick`、`control_schedule`、`take_over`、`return_to_ai`、`process_inbound_event`、`check_overdue_deadlines` 等全部正式方法。
- 更新契約：`specs/workbench/api-contract.md` 第 62 行改寫為「測試直接在合成渠道以 `advance_review` 推進審核，工作台不提供模擬結果的命令」；本檔第 29 行同步改指 `run_worker_tick`、模擬渠道 `advance_review` 與 `api-contract.md` 的「執行及進度」一節。
- 遷移六份測試（共 14 處呼叫，全數改為直接持有 `OtaDelayedPublicationMock` 或 `CountingChannel` 並讀回原持久化 `ACTION` 任務的 `business_key` 核對 `tenant_id`、`work_id`、`operation == "publication.update"` 與 `channel`）：
  1. `tests/workbench_service_test.py`（6 處呼叫；新增服務方法移除斷言、重載服務原鍵查核不重派、跨租戶 `advance_review` 拒收 3 例回歸）
  2. `tests/full_v1_application_views/test_external_result_consistency.py`（2 處呼叫；新增跨租戶 `advance_review` 拒收斷言）
  3. `tests/full_v1_application_views/test_stopped_work_consistency.py`（1 處呼叫）
  4. `tests/full_v1_application_views/test_terminal_failure_consistency.py`（2 處呼叫）
  5. `tests/full_v1_interaction/test_client.py`（1 處呼叫；新增三次 `GET` 前後 `submissions`／`lookups` 不變斷言）
  6. `tests/db/full_v1_execution/test_workbench_persistence_and_auth.py`（2 處呼叫；新增重啟讀回原任務鍵一致性與跨租戶 `advance_review` 拒收斷言；因 `make_mock_connector` 綁定 `MockAccount(tenant_id=tenant_a)`，跨租戶呼叫會先經 `_check_scope` 拋 `PermissionError("tenant mismatch")`，R1 已修正原誤寫之 `KeyError`。本檔 3 項 PG 測試於本機皆 `skipped`，待 hosted `db-repository-tests` 實跑）

### 驗證紀錄（§0.7）

修前基線為 `f147919b6d83789cbd9f82df484257006722fc6c`；修後驗證執行於本卡 worktree（系統 Python 3.12，另以既有快取 venv `/home/hsinping_hung_cctech_support_com/.cache/fv1-ui-operations-dev-venv/bin/python` 執行含 `psycopg 3.2.3` 之套件，Node 前端回歸）。

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
|---|---|---|---|---|
| 驗收 1／正式工作台移除模擬審核入口且無殘留引用 | `services/workbench/service.py`、`specs/workbench/api-contract.md:62`、`specs/workbench/acceptance-trace.md:29`、`tests/workbench_service_test.py:745-748` | 修前（`f147919b`）：全庫反向搜尋命中 17 處（定義 1、六份測試呼叫 14、兩份規格 2）。修後：僅命中 `tests/workbench_service_test.py:745,746,748` 共 3 處否定斷言（`hasattr` 為 `False`、`getattr` 拋 `AttributeError`）；`services/`、`specs/` 與其餘 5 份測試皆為 0 命中 | `rg -n --hidden -g '!.git/**' -g '!originals/**' "<retired-symbol>" .` → exit 0（修前 17 處 → 修後僅 3 處否定斷言）；`git diff --name-only origin/dev` → 精確 9 檔 | 歷史 Git commit 與 `originals/` 不改寫 |
| 驗收 2／六份測試遷移至既有渠道 `advance_review` 並驗證原任務鍵 | 上述 6 份測試檔案 | 六份測試不再透過服務轉接或自行拼接鍵值呼叫；改由原持久化 `ACTION` 任務讀回 `business_key`，並逐筆核對 `tenant_id`、`work_id`、`operation == "publication.update"` 與 `channel` | `python -m py_compile`（7 份 Python 檔）→ exit 0；`python3 -m unittest tests.workbench_service_test -q` → 49 tests OK（exit 0） | `tests/db/...` PG 實體重啟斷言須待 hosted CI 執行 |
| 驗收 3／成功、拒絕、停止後晚到、部分完成、重啟、跨租戶、唯讀 GET 與重播防重回歸 | `tests/workbench_service_test.py`、`tests/full_v1_application_views/*`、`tests/full_v1_interaction/test_client.py`、`tests/connector_*` | 修前基線：系統 `python3` 配對與渠道測試 97 passed、應用檢視與執行生命週期 137 passed；快取 venv 互動與渠道一致性 114 passed、PG 檔 3 skipped。修後：系統 `python3` 合計 231 passed；快取 venv 含六份非 DB 配對＋互動＋五份渠道契約／一致性測試 214 passed；PG 檔 3 skipped（收集成功、無語法／匯入錯誤）；前端 11/11、原型 18/18。PG 檔跨租戶 `advance_review` 斷言於 R1 修正為 `PermissionError(match="tenant mismatch")`，免 PG probe 實測見下方 R1 退修表 | `python3 -m pytest -q tests/workbench_service_test.py tests/full_v1_application_views/ tests/connector_contract_test.py tests/full_v1/connectors/ tests/full_v1/execution/test_execution_policy.py tests/full_v1/execution/test_execution_worker_and_lifecycle.py` → 231 passed（exit 0）；`.../fv1-ui-operations-dev-venv/bin/python -m pytest -q tests/workbench_service_test.py tests/full_v1_application_views/test_external_result_consistency.py tests/full_v1_application_views/test_stopped_work_consistency.py tests/full_v1_application_views/test_terminal_failure_consistency.py tests/full_v1_interaction/test_client.py tests/connector_contract_test.py tests/connector_result_status_consistency_test.py tests/connector_pending_unknown_reference_test.py tests/connector_success_reference_test.py tests/connector_reconciliation_token_test.py` → 214 passed（exit 0）；`.../fv1-ui-operations-dev-venv/bin/python -m pytest -q tests/db/full_v1_execution/test_workbench_persistence_and_auth.py` → 3 skipped（exit 0）；`node tests/workbench_frontend_test.cjs` → 11/11 PASS；`node tests/prototype-regression.cjs` → 18/18 PASS | **略過／未驗（VM 限制）**：本 VM 未提供 PostgreSQL 且禁止啟動 Docker Compose／瀏覽器／dev server，`tests/db/full_v1_execution/test_workbench_persistence_and_auth.py` 3 項未於本機實跑，待核准後由同一候選 SHA 之 hosted `db-repository-tests` 執行 |
| 驗收 4／契約與追溯同步並保留正式 worker、查核與歷史證據 | `specs/workbench/api-contract.md:62`、`specs/workbench/acceptance-trace.md:29` 及本節 | 保留既有 ENG-06／R1／DEV-2 歷史紀錄與所有原測試斷言；靜態倉庫檢查、秘密衛生與空白差異皆通過 | `python3 scripts/validate_repository.py` → passed（exit 0）；`python3 scripts/check_secret_hygiene.py` → passed（exit 0）；`git diff --check origin/dev` → exit 0 | 無 |
| 驗收 5／單一 PR、快速檢查、完整 CI 與異家獨立審查 | 本分支 `antigravity/fv1-retire-duplicates-dev-16` 單一 PR → `dev` | 前候選 `6e922d0913310d639a33b5d373698862c50b8e57` 之 hosted `validate-fast` run `52788187203` 通過（DB 兩項 skipped），經 `Claude` R1 退修 F1／F2（見下表）；修正版提交後將以新 SHA 重跑 `validate-fast` 並重新交審 | 詳見 PR #638 紀錄與新候選 handoff 訊息；本表於最終提交前寫入 | `ci-full`（含 `validate`、`db-migration-lifecycle`、`db-repository-tests` 及命中路徑時之瀏覽器工作）待 `Claude` 對新候選 SHA 異家核准後由派工器觸發並收錄；母卡 `FV1-RETIRE-DUPLICATES` 保留 UI、雙角色旅程、逐租戶退役與回復驗收 |

### R1 退修修復紀錄（Claude，前候選 `6e922d0913310d639a33b5d373698862c50b8e57`）

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
|---|---|---|---|---|
| F1（阻擋，驗收 3、5）／PG 測試跨租戶 `advance_review` 斷言例外型別錯誤 | `tests/db/full_v1_execution/test_workbench_persistence_and_auth.py:176-177`；`tests/db/full_v1_execution/_helpers.py:40`（`make_mock_connector` 綁定 `MockAccount`）；`connectors/mocks/account.py:104-106`（`_check_scope`）；`connectors/mocks/ota_delayed_publication.py:189-195`（`advance_review`）。**例外型別區分**：綁定 `MockAccount` 之渠道先經 `_check_scope` 拋 `PermissionError("tenant mismatch")`；未綁帳號之 `OtaDelayedPublicationMock()`／`CountingChannel`（`tests/workbench_service_test.py`、`tests/full_v1_application_views/test_external_result_consistency.py`）才於 `_backend.get` 查無紀錄時拋 `KeyError`，原兩檔維持 `KeyError` 不動。本次未修改 mock、helper 或正式服務 | 舊版預期（`6e922d09`）：以 `make_mock_connector("tenant-a", "acc-1", ts)` 送出後用 `pytest.raises(KeyError)` 呼叫 `advance_review("tenant-b", key, "LIVE_VERIFIED")`，實際逸出 `PermissionError: tenant mismatch`（`OLD_PROBE_EXIT=1`）。修正版預期：改為 `pytest.raises(PermissionError, match="tenant mismatch")`，probe 通過（`FIXED_PROBE_EXIT=0`），原紀錄維持 `SUBMITTED`（`reconcile` 仍回 `Pending`），原租戶隨後呼叫 `advance_review("tenant-a", key, "LIVE_VERIFIED")` 可正常推進（`reconcile` 回 `Succeeded`） | 快取 venv `/home/hsinping_hung_cctech_support_com/.cache/fv1-ui-operations-dev-venv/bin/python`（`psycopg 3.2.3`、`pytest 8.3.4`）：舊版 probe（`pytest.raises(KeyError)`）→ exit 1、`PermissionError: tenant mismatch`（`connectors/mocks/account.py:106`）；修正版 probe（`pytest.raises(PermissionError, match="tenant mismatch")` + `Pending` → `Succeeded` 斷言）→ exit 0、`fixed probe ok: PermissionError(tenant mismatch), remained Pending, then tenant-a Succeeded`。本表隨 R1 修正提交落地 | 免 PG probe 僅驗證 `make_mock_connector` 跨租戶拒收與狀態保留；`tests/db/full_v1_execution/test_workbench_persistence_and_auth.py` 3 項於本機仍為 `3 skipped`（VM 無 PostgreSQL 且禁止啟動 Docker Compose），PG 整體待新候選核准後由 hosted `db-repository-tests` 執行 |
| F2（附帶證據同步，驗收 5）／DEV-16 節補記 PG 跨租戶斷言重現與例外型別區分 | `specs/workbench/acceptance-trace.md` DEV-16 節（本節清單第 6 項、驗收 3／5 與本表） | 舊版（`6e922d09`）僅稱已補 PG 跨租戶斷言，未區分帳號綁定與未綁帳號渠道之例外型別，亦未記錄免 PG probe 重現結果；修正版已補齊 F1 舊版重現→修正結果、命令、退出碼、版本、例外型別差異，並明列 PG 整體仍待 hosted `db-repository-tests` 執行；未將退役符號原字面寫入 `specs/` | `python3 scripts/validate_repository.py` → passed（exit 0）；`python3 scripts/check_secret_hygiene.py` → passed（exit 0）；`git diff --check origin/dev` → exit 0；全庫反向搜尋確認 `specs/` 0 命中（僅 `tests/workbench_service_test.py:745,746,748` 共 3 處否定斷言） | 靜態與文件核對不替代 hosted PG 實跑；新候選 `validate-fast` 結果記於 PR #638 與 handoff 訊息 |
