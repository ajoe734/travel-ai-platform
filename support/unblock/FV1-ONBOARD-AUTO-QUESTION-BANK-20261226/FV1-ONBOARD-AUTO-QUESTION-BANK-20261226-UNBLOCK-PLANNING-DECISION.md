# FV1-ONBOARD-AUTO-QUESTION-BANK-20261226 的規劃與範圍切分決議

日期：`2026-12-27`｜任務：`FV1-ONBOARD-AUTO-QUESTION-BANK-20261226-UNBLOCK-PLANNING-DECISION`｜Owner：`Antigravity2`｜Reviewer：`Codex2`｜基線 `origin/dev`：`32a9357c670dee577fb4a366e71c9bc1d43f3dd7`

父任務：`FV1-ONBOARD-AUTO-QUESTION-BANK-20261226`（PR #549，候選 `bbe7b8f297d969def14f882efc96dd3f653a5593`，目前 `blocked`；因 `Codex2` 第 3 輪退修 F1 指出 `ragflow_sync` 預設允許略過自動題庫通知，且正式／非測試呼叫端未接線受管派送器）。

## 決議摘要（採方案 A）

本案採**方案 A：精確檔案 `write_scopes` 擴充＋`ragflow_sync` 預設失敗封閉＋與 `FV1-APP-SINGLE-ENTRY` 明確範圍切分**。

不採方案 B（等待 `VOICE-E2E-TRAVEL-01-DEV-71` 與 `FV1-RAG-ANSWER-QUALITY` 合併後再動）：

1. 經核對遠端分支實際差異，本案須修改的 5 個新增精確路徑與兩個進行中任務**皆無實質檔案衝突**。
2. `VOICE-E2E-TRAVEL-01-DEV-72`（`todo`）依賴父卡 `FV1-ONBOARD-AUTO-QUESTION-BANK-20261226`；採方案 B 會無故序列化關鍵路徑，延後 `DEV-72` 與後續驗收候選更換。

### 精確擴充父卡 `write_scopes`

僅新增下列 5 個精確路徑，**不放寬**至整個 `services/application/` 或 `tests/full_v1/application/`：

1. `services/application/__main__.py`
2. `tests/full_v1/application/test_onboarding_question_bank_wiring.py`
3. `scripts/ragflow_live_measurement.py`
4. `tests/test_ragflow_live_measurement.py`
5. `tests/db/full_v1_voice/test_travel_gateway_pg.py`

> [!NOTE]
> `tests/db/full_v1_source_context/test_knowledge.py` 已在父卡既有的 `tests/db/full_v1_source_context/` 範圍內；限定只修改第 46 行顯式傳入 `require_index_change=False`，與 `FV1-RAG-ANSWER-QUALITY` 無語意衝突。

## 平行任務衝突核對表

以下差異皆於基線 `origin/dev`（`32a9357c670dee577fb4a366e71c9bc1d43f3dd7`）以 `git diff --stat origin/dev...<branch>` 與任務板 `show` 核對。

| 任務 ID | 狀態／Owner | 實際改檔／待辦範圍 | 與本案 5 個精確路徑衝突 | 協調要求 |
| --- | --- | --- | --- | --- |
| `VOICE-E2E-TRAVEL-01-DEV-71` | `in_progress`／`Claude`（`origin/claude/voice-e2e-travel-01-dev-71`） | 21 檔，含 `services/application/{booking,decisions,http,refunds}.py` 與 `tests/full_v1/application/test_decisions.py` | **無檔案衝突**（未改 `__main__.py`、`threads.py` 或 `test_onboarding_question_bank_wiring.py`） | 父卡不得修改 `services/application/http.py`、`threads.py`、`booking.py`、`decisions.py`、`refunds.py` |
| `FV1-RAG-ANSWER-QUALITY` | `in_progress`／`Claude`（`origin/claude/fv1-rag-answer-quality`，`fcb57219`） | 4 檔：`docs/verification/ragflow-live/evidence-judge.md`、`services/source_context/evidence_judge.py`、`tests/full_v1/acceptance/test_cross_channel_knowledge.py`、`tests/full_v1/source_context/test_evidence_judge.py` | **無檔案衝突**（未改 `tests/db/full_v1_source_context/test_knowledge.py`） | Claude 另請求擴充 `tests/full_v1/source_context/test_question_bank.py`（與父卡既有 `tests/full_v1/source_context/` 重疊）；請 Supervisor 協調兩卡對該檔的合併順序 |
| `FV1-APP-SINGLE-ENTRY` | `backlog`／`Antigravity`（P0，依賴 `DEV-71`） | 負責統一 [threads.py](../../../services/application/threads.py) 的 `create_application`、遷移 `__main__.py`／[run_full_v1.py](../../../scripts/run_full_v1.py) 並淘汰重複組裝；另持有 `.artifacts/task-drafts/phone` 的 `e6cbdfcc` 草稿 | **無行級衝突**（`e6cbdfcc` 僅修 `__main__.py` 停機區段，與第 74–140 行 `create_dev_application`／`onboarding_command` 不重疊） | 父卡不得動 `threads.py`、`http.py`、`run_full_v1.py`；正式受管組裝統一由 `FV1-APP-SINGLE-ENTRY` 接力（見下方範圍切分） |
| `FV1-RETIRE-DUPLICATES` | `backlog`／`Antigravity`（P0，依賴 `FV1-UI-OPERATIONS`） | 遷移殘留 caller 並刪除重複入口與廢程式 | **無衝突**（尚未開工） | 後續盤點時保留 `ManagedOnboardingRuntime`／`SourceIngestionDispatcher` 為唯一受管導入與索引派送路徑 |
| `VOICE-E2E-TRAVEL-01-DEV-72` | `todo`／`Antigravity`（依賴父卡） | 退回母卡並開始更換驗收候選 | **依賴父卡** | 採方案 A 可避免 `DEV-72` 被 `DEV-71` 與 `FV1-RAG-ANSWER-QUALITY` 不必要地卡住 |

## 父卡核定修復邊界（Codex2 第 3 輪 F1）

父卡須保留 PR #549（`bbe7b8f297d969def14f882efc96dd3f653a5593`）已發布歷史，**以新提交修復，不得 rebase、amend 或 force-push**。

### (a) `ragflow_sync` 預設失敗封閉

- 在 [ragflow_sync.py](../../../services/source_context/ragflow_sync.py) 將 `reconcile_document_index`（候選 `bbe7b8f2` 行 `:3551-3574`）與 `withdraw_source_document`（`:4138-4161`）的預設參數改為 `require_index_change: bool = True`。
- 未提供 `on_index_change` 且未顯式傳入 `require_index_change=False` 時，必須在執行前拒絕，不得靜默回傳 `INDEXED` 或撤回完成。

### (b) 合法低階／純檢索量測呼叫端顯式退出

依全倉掃描結果（`origin/dev` `32a9357c`），除父卡已修改之 onboarding 協調模組與 `tests/full_v1/source_context/test_question_bank.py`、`tests/db/full_v1_source_context/test_question_bank.py` 外，其餘直接呼叫 `reconcile_document_index`／`withdraw_source_document` 的位置皆屬低階同步測試或正式 RAGFlow 實測工具，須顯式傳入 `require_index_change=False`：

- [ragflow_live_measurement.py](../../../scripts/ragflow_live_measurement.py) 第 1738、1793、1832 行：依父卡界線「結果不得登錄為 `ragflow_measurements`」，正式 RAGFlow 實測工具必須顯式退出自動出題，避免自動題庫混入正式量測結果。
- [test_ragflow_live_measurement.py](../../../tests/test_ragflow_live_measurement.py)（第 1517、1656 行周邊 mock 斷言）：補齊斷言上述三處呼叫皆顯式傳入 `require_index_change=False`。
- [test_travel_gateway_pg.py](../../../tests/db/full_v1_voice/test_travel_gateway_pg.py) 第 536 行。
- [test_knowledge.py](../../../tests/db/full_v1_source_context/test_knowledge.py) 第 46 行（已在父卡既有 scope 內，僅改該呼叫）。
- 父卡既有 scope 內的 [test_ragflow_sync_unit.py](../../../tests/full_v1/source_context/test_ragflow_sync_unit.py) 與 [test_ragflow_isolation.py](../../../tests/db/full_v1_source_context/test_ragflow_isolation.py)：低階同步案例顯式傳入 `require_index_change=False`，並補預設 `require_index_change=True` 失敗封閉回歸案例。

### (c) `services/application/__main__.py` 受管組裝接線

- 全倉非測試呼叫 `Onboarding(` 的位置**僅存** [\_\_main\_\_.py](../../../services/application/__main__.py) 第 132–133 行（位於 `create_dev_application` → `onboarding_command`）。
- 在 `create_dev_application` 新增選用關鍵字參數 `onboarding_runtime: ManagedOnboardingRuntime | None = None`，驗證型別並禁止未配置之 `Onboarding` 或繞過 `SourceIngestionDispatcher`；取代第 132–133 行每次請求重建 `Onboarding({})` 的寫法：
  - 當提供 `onboarding_runtime` 時，由應用組裝常駐持有 `Onboarding`／`OnboardingQuestionBank`／`SourceIngestionDispatcher`，並確保索引變動於交易外且連線 `IDLE` 時走受管派送路徑。
  - 當 `onboarding_runtime` 為 `None` 時，維持 [run_full_v1.py](../../../scripts/run_full_v1.py) 與既有 8 個測試檔（共 9 個呼叫檔、16 處 `create_dev_application(...)` 呼叫）的向後相容，但對需要題庫／索引派送的操作一律失敗封閉，不得靜默略過。
- 新增 `tests/full_v1/application/test_onboarding_question_bank_wiring.py`，經由 `create_dev_application(..., onboarding_runtime=...)` 驗證 `INDEXED`、`withdraw`、`replay` 自動產出 `FREEZE -> MEASURE`，以及未配置入口拒絕／失敗封閉。

## 範圍切分與後續接力（Scope Cut → `FV1-APP-SINGLE-ENTRY`）

1. 父卡 `FV1-ONBOARD-AUTO-QUESTION-BANK-20261226` **不得修改** [threads.py](../../../services/application/threads.py)、`services/application/http.py` 或 [run_full_v1.py](../../../scripts/run_full_v1.py)：
   - 避免與進行中的 `VOICE-E2E-TRAVEL-01-DEV-71` 發生檔案衝突。
   - 保留 `FV1-APP-SINGLE-ENTRY` 驗收 1 的紅轉綠基準（其預期 `create_application` 初期尚未接通導入路由而回傳 422）。
   - 不另建第二套受管應用入口或平行 server。
2. [threads.py](../../../services/application/threads.py) 中 `create_application` 的正式受管導入接線，以及遷移／淘汰 `__main__.py` 重複組裝，統一由 P0 卡 `FV1-APP-SINGLE-ENTRY` 承接。
3. `FV1-APP-SINGLE-ENTRY` 接通受管導入時，**必須**注入 `ManagedOnboardingRuntime` 並透過 `SourceIngestionDispatcher` 派送來源索引／撤回／重播，不得退回 `Onboarding({})` 或以 `require_index_change=False` 繞過正式管線。
4. 自動題庫之獨立來源標示、禁止登錄為 `ragflow_measurements`、以及正式驗收比較頁維持原規定，本決議不修改任何正式驗收條件（見 [question-bank.md](../../../specs/full_v1/source_context/question-bank.md)）。

## 驗收與證據對照（AI Collaboration Guide §0.7）

依據 [AI_COLLABORATION_GUIDE.md](../../../AI_COLLABORATION_GUIDE.md) §0.7。本任務為純規劃決議文件交付，**不修改產品程式碼**，因此產品前後重現欄位標示不適用並說明原因。

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| 決議 missing product/contract decision（Acceptance 1） | 父卡 PR #549 `bbe7b8f2` 退修 F1；全倉掃描 `ragflow_sync` 與 `Onboarding(` 呼叫端；本檔「決議摘要」與「父卡核定修復邊界」 | 純規劃文件，不適用產品前後重現；基線 `32a9357c` 已確認 5 個外部精確路徑及 `create_dev_application` 唯一非測試 `Onboarding(` 入口 | `rg -n "reconcile_document_index\|withdraw_source_document\|replay_document_index_change" services/ scripts/ tests/`、`rg -n "Onboarding\(" services/ scripts/ tests/`、`rg -n "create_dev_application\|/v1/onboarding" services/ scripts/ tests/`（皆 exit 0） | 尚未執行父卡修復實作、PG16 與真實供應商／RAGFlow |
| 記錄決定、scope cut 與後續接力（Acceptance 2） | `DEV-71`、`FV1-RAG-ANSWER-QUALITY`、`FV1-APP-SINGLE-ENTRY`、`FV1-RETIRE-DUPLICATES`、`DEV-72` 狀態與遠端分支差異；本檔「平行任務衝突核對表」與「範圍切分與後續接力」 | 不適用產品前後重現；確認 5 個精確路徑無平行檔案衝突，並將 `create_application` 接線明確切給 `FV1-APP-SINGLE-ENTRY` | `git diff --stat origin/dev...origin/claude/voice-e2e-travel-01-dev-71`、`git diff --stat origin/dev...origin/claude/fv1-rag-answer-quality`、`$STATUS_CLI show`（皆 exit 0） | `FV1-RAG-ANSWER-QUALITY` 請求之 `tests/full_v1/source_context/test_question_bank.py` 合併順序待 Supervisor 協調 |
| Canonical 文件交付與靜態檢查（Acceptance 3） | 本檔 `support/unblock/FV1-ONBOARD-AUTO-QUESTION-BANK-20261226/FV1-ONBOARD-AUTO-QUESTION-BANK-20261226-UNBLOCK-PLANNING-DECISION.md` | 純文件新增，無舊版行為可重現 | `python3 scripts/validate_repository.py`（exit 0：12 original files、1628 local documentation links、5 JS scripts）；`python3 scripts/check_secret_hygiene.py`（exit 0）；`git diff --check`（exit 0）；commit/push/PR 狀態見本卡 machine truth | 本執行環境 `gh auth status` 未登入且無 git credential helper；若推送失敗將如實登錄 `blocker`，不偽造 PR 或 handoff |
| 更新父卡具體下一步（Acceptance 4） | 本檔 `## PARENT_NEXT`；orchestrator `apply_unblock_parent_resolution` 僅寫回父卡 `status`／`next`，不會自動更新 `write_scopes` | 受限跨卡 worker fence，本 worker 不直接寫入父卡 `ai-status.json` | 僅透過 `ai-status.sh` 更新本卡狀態；由 Supervisor 於恢復父卡前／同時加入 5 個精確路徑至父卡 `write_scopes` | 待本卡經審查與合併（或 Supervisor 人工採納決議）後實際套用父卡 `write_scopes` 與狀態 |

## PARENT_NEXT

> [!IMPORTANT]
> Orchestrator 的 `apply_unblock_parent_resolution` 只會寫回父卡 `status` 與 `next`，**不會自動修改父卡 `write_scopes`**。請 Supervisor 在恢復 `FV1-ONBOARD-AUTO-QUESTION-BANK-20261226` 為 `todo`／`in_progress`（`owner=Antigravity`、`reviewer=Codex2`）之前或同時，先將以下 5 個精確路徑加入父卡 `write_scopes`：
>
> - `services/application/__main__.py`
> - `tests/full_v1/application/test_onboarding_question_bank_wiring.py`
> - `scripts/ragflow_live_measurement.py`
> - `tests/test_ragflow_live_measurement.py`
> - `tests/db/full_v1_voice/test_travel_gateway_pg.py`
>
> 並請留意協調 `FV1-RAG-ANSWER-QUALITY` 所請求之 `tests/full_v1/source_context/test_question_bank.py` 合併順序。

建議寫回父卡 `FV1-ONBOARD-AUTO-QUESTION-BANK-20261226` 的 `next`：

`規劃決議已採方案 A（見 support/unblock/FV1-ONBOARD-AUTO-QUESTION-BANK-20261226/FV1-ONBOARD-AUTO-QUESTION-BANK-20261226-UNBLOCK-PLANNING-DECISION.md）。保留 PR #549（bbe7b8f2）歷史，以新提交修復（不 rebase/amend/force-push）：(1) 將 services/source_context/ragflow_sync.py 的 reconcile_document_index 與 withdraw_source_document 預設改為 require_index_change=True（失敗封閉）；(2) scripts/ragflow_live_measurement.py:1738,1793,1832（正式實測工具，不得混入自動題庫）、tests/db/full_v1_voice/test_travel_gateway_pg.py:536、tests/db/full_v1_source_context/test_knowledge.py:46 及既有低階同步測試顯式傳入 require_index_change=False，並在 tests/test_ragflow_live_measurement.py 補斷言；(3) services/application/__main__.py 的 create_dev_application 注入選用 onboarding_runtime: ManagedOnboardingRuntime | None = None 常駐持有（未配置時對需題庫／索引派送操作失敗封閉），補 tests/full_v1/application/test_onboarding_question_bank_wiring.py 經此入口驗證 INDEXED/withdraw/replay 自動產出 FREEZE -> MEASURE；(4) 不得修改 services/application/threads.py、http.py 或 scripts/run_full_v1.py，create_application 正式受管導入接線切給 FV1-APP-SINGLE-ENTRY。完成驗證並推送新 SHA 後重交 Codex2 獨立審查。`
