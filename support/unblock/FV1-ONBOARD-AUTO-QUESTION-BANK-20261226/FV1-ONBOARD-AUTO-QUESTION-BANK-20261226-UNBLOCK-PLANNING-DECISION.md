# FV1-ONBOARD-AUTO-QUESTION-BANK-20261226 的規劃與範圍切分決議

日期：`2026-12-27`｜任務：`FV1-ONBOARD-AUTO-QUESTION-BANK-20261226-UNBLOCK-PLANNING-DECISION`｜Owner：`Claude`（接手；`ca3be877`、`e4bd6c91` 作者為 `Antigravity2`）｜Reviewer：`Codex2`｜基線 `origin/dev`：`41f83ca7bf25117072da01e52f168851ba033e86`（已含 PR #560 `FIX-PHONE-SHUTDOWN-RACE-20261227`）｜前版候選：`ca3be877e8fbc5e8d74eb1e76e564e097b7b4d75`（PR #558，`Codex2` 以 F1 退修）

父任務：`FV1-ONBOARD-AUTO-QUESTION-BANK-20261226`（PR #549，候選 `bbe7b8f297d969def14f882efc96dd3f653a5593`，目前 `status=blocked`、`waiting_for=Codex2`；因 `Codex2` 第 3 輪退修 F1 指出 `ragflow_sync` 預設允許略過自動題庫通知，且正式／非測試呼叫端未接線受管派送器）。

## 決議摘要（改採「序列化釋放＋精確擴充＋既有 State Actions 落盤」）

本版**明確撤回**前版 `ca3be877` 將 5 個新增路徑判定為「無檔案衝突」並主張立即並行採方案 A 的建議。經重新核對任務板機器真實狀態（`ai-status.sh show`）與各卡 `write_scopes`／`depends_on` 後，結論修正如下：

1. **撤回前版兩項誤判**：
   - 進行中的 `VOICE-E2E-TRAVEL-01-DEV-71`（`in_progress`，owner `Claude`）之 canonical `write_scopes` 涵蓋**整個** `services/application/` 與 `tests/full_v1/application/`；排隊中的 `FV1-APP-SINGLE-ENTRY` 及其下游亦涵蓋同兩個完整目錄。分支 diff 暫未改到 `__main__.py`，**不等於**沒有 canonical `write_scopes` 重疊。
   - 進行中的 `FV1-RAG-ANSWER-QUALITY`（`in_progress`，owner `Claude`）之 canonical `write_scopes` 明列 `tests/db/full_v1_source_context/test_knowledge.py` 與 `tests/full_v1/source_context/test_question_bank.py`，且遠端分支 `be5de781` 已修改 `test_question_bank.py`（12 行）。
   - 前版認為「等待 `DEV-71` 與 `FV1-RAG-ANSWER-QUALITY` 會延後 `VOICE-E2E-TRAVEL-01-DEV-72`」亦與機器真實狀態不符：`DEV-72` 的 `depends_on` **已經同時包含** `VOICE-E2E-TRAVEL-01-DEV-71`、`FV1-RAG-ANSWER-QUALITY`、`FV1-ONBOARD-AUTO-QUESTION-BANK-20261226` 與 `FV1-RETIRE-DUPLICATES`（以及 `DEV-70`、`FV1-ONBOARD-DYNAMIC-VERTICAL-20261226`）。序列化父卡於 `DEV-71` 與 `FV1-RAG-ANSWER-QUALITY` 合併之後，**不會**對 `DEV-72` 增加額外關鍵路徑延遲。
2. **具約束力的決議**：
   - **目前不得宣告無衝突，亦不得恢復父卡**：`FV1-ONBOARD-AUTO-QUESTION-BANK-20261226` 維持 `blocked`，直到 `VOICE-E2E-TRAVEL-01-DEV-71` 與 `FV1-RAG-ANSWER-QUALITY` 皆合併至 `origin/dev`（`status=done`）。
   - **透過既有 `ai-status.sh assign` 鎖定 `depends_on` 順序**：將 `VOICE-E2E-TRAVEL-01-DEV-71` 與 `FV1-RAG-ANSWER-QUALITY` 加入父卡 `depends_on`；同時將 `FV1-ONBOARD-AUTO-QUESTION-BANK-20261226` 加入 `FV1-APP-SINGLE-ENTRY` 的 `depends_on`（無環：既有 `FV1-UI-MERCHANT` 已同時依賴 `FV1-UI-TRAVELER` 與 `FV1-ONBOARD-AUTO-QUESTION-BANK-20261226`）。
   - **僅於兩張重疊的 `in_progress` 卡皆為 `done` 後，才擴充父卡 5 個精確路徑 `write_scopes`**：由 Supervisor 透過既有 `ai-status.sh assign` 搭配 `TASK_METADATA_JSON` 寫入全部 14 條 canonical `write_scopes`（原 9 條＋精確 5 條），**絕不放寬**至整個 `services/application/` 或 `tests/full_v1/application/`。
   - **透過既有 `ai-status.sh resume-blocked` 恢復父卡**：於 scope 寫入並以 `show` 核對後，由 Supervisor 帶入 `## PARENT_NEXT` 恢復父卡至 `todo`；不帶 `TASK_RESUME_HELPER_ID`（原因見「接手核對」修正一）。
   - **不需另開 follow-up task 來寫入父卡 scope**：既有 `ai-status.sh assign` 與 `ai-status.sh resume-blocked` 即為 canonical state actions；而 `threads.py` 的 `create_application` 受管導入接線（scope cut）繼續路由至既有 P0 任務 `FV1-APP-SINGLE-ENTRY`。

## 接手核對（2026-12-27，`Claude`）

本節以 `e4bd6c91f62fddef518d63a5e098cd2d32354695` 為基礎，核對時 `origin/dev` 為 `4b47701e21a26d539c10ce2bedc47c66f7b9b96f`。下方表格的分支版本是 `e4bd6c91` 撰寫當時的快照，現況以本節為準；三項決議（序列化釋放、五個精確路徑、單一入口後接）不變。

- **`VOICE-E2E-TRAVEL-01-DEV-71`**：仍為 `in_progress`，遠端已到 `2169531a08944678b5c24443a3d706db200f10ad`（原列為未推的 `980cd9ac`、`65da9d67` 已推送）。相對 `origin/dev` 仍是 21 檔，未改 `__main__.py`；canonical `write_scopes` 仍含整個 `services/application/` 與 `tests/full_v1/application/`。
- **`FV1-RAG-ANSWER-QUALITY`**：仍為 `in_progress`，遠端已到 `4c47b32e`，其 HEAD 是比較版，不是候選。仍修改 `tests/full_v1/source_context/test_question_bank.py` 12 行，未改 `tests/db/full_v1_source_context/test_knowledge.py`。
- **PR #560** 已合併（`41f83ca7`）。`41f83ca7..4b47701e` 只有 #552、#561，未動到本檔列出的任何路徑。
- **修正一：Action 3 原寫法無法執行。** 本卡的 `resolved_parent_status` 是 `blocked`，合併時會保留。`resume-blocked` 帶 `TASK_RESUME_HELPER_ID` 時會呼叫 `parent_resume_blocker`（`control_plane/domain/unblock_resolution.py:18-44`），並以 `helper keeps parent blocked` 拒絕。改為由 Supervisor 不帶該變數直接恢復；同一函式的說明載明這是獨立的正式操作。
- **修正二：合併時會把舊問句寫回父卡。** 本卡的 `resolved_parent_next` 仍是決議前的「方案 A／方案 B，請 Supervisor 決定」，`apply_unblock_parent_resolution` 會將它寫入父卡 `next`。新增 Action 0，在合併前換成本決議的下一步。

## 逐路徑 Scope Owner、機器狀態衝突與精確執行順序

以下皆以機器真實狀態 `ai-status.sh show`（區分 canonical `write_scopes` 所有權與遠端分支實際 diff）及 `origin/dev`（`41f83ca7bf25117072da01e52f168851ba033e86`）逐項核對。涵蓋擬新增的 5 個精確路徑，以及與 `FV1-RAG-ANSWER-QUALITY` 重疊的 2 個父卡既有路徑：

| 路徑 | 既有 Canonical `write_scopes` 擁有者（狀態／Owner） | 分支實際 diff 現況 | 衝突判定（依 `write_scopes`） | 精確所有權與合併順序 | 硬邊界 |
| --- | --- | --- | --- | --- | --- |
| `services/application/__main__.py` | `VOICE-E2E-TRAVEL-01-DEV-71`（`in_progress`／`Claude`，含 `services/application/`）；`FV1-APP-SINGLE-ENTRY` 及其下游 `FV1-UI-WORKSPACE` → `FV1-UI-THREAD-CONTENT` → `FV1-UI-TRAVELER` → `FV1-UI-MERCHANT` → `FV1-UI-OPERATIONS` → `FV1-RETIRE-DUPLICATES`（皆 `backlog`／`Antigravity`，含 `services/application/`）；`FIX-PHONE-SHUTDOWN-RACE-20261227`（已 `done`，PR #560 `41f83ca7`，已釋放） | `DEV-71` 遠端 `e50b58e3` 改 21 檔（含 `booking.py`/`decisions.py`/`http.py`/`refunds.py`，本機另存未推 `980cd9ac`/`65da9d67`）；#560 已改 `__main__.py` 停機區段 14 行並合入 `origin/dev` | **有 canonical `write_scopes` 重疊**（與 `in_progress` 的 `DEV-71` 及後續 `backlog` 的 `FV1-APP-SINGLE-ENTRY` 等同目錄重疊） | **Phase 1**：`DEV-71` 合併釋放 → **Phase 2**：父卡取得單檔 `write_scopes` 並先 `git merge origin/dev`（保留 #560 與 `DEV-71`）後完成接線與合併 → **Phase 3**：`FV1-APP-SINGLE-ENTRY` 接手遷移並統一 `create_application` | 父卡**僅可**修改 `__main__.py` 的 `create_dev_application`／`onboarding_command` 注入；嚴禁修改 `threads.py`、`http.py`、`booking.py`、`decisions.py`、`refunds.py`、`run_full_v1.py`，亦不得改動 #560 停機邏輯 |
| `tests/full_v1/application/test_onboarding_question_bank_wiring.py`（新檔） | `VOICE-E2E-TRAVEL-01-DEV-71`（`in_progress`／`Claude`，含 `tests/full_v1/application/`）；`FV1-APP-SINGLE-ENTRY` 及同條下游 `FV1-UI-*`／`FV1-RETIRE-DUPLICATES`（皆 `backlog`／`Antigravity`，含 `tests/full_v1/application/`） | 該檔尚未存在於 `origin/dev` 或任何分支；`DEV-71` 遠端已改 `tests/full_v1/application/test_decisions.py` | **有 canonical `write_scopes` 重疊**（與 `DEV-71` 及 `FV1-APP-SINGLE-ENTRY` 等之完整測試目錄重疊） | **Phase 1**：`DEV-71` 合併釋放 → **Phase 2**：父卡取得此單一新檔 `write_scopes`（不取得整目錄）並完成新增與合併 → **Phase 3**：`FV1-APP-SINGLE-ENTRY` 接手維持或遷入統一入口測試 | 父卡**不得**修改或刪除 `tests/full_v1/application/` 下任何既有測試檔，僅新增此檔 |
| `scripts/ragflow_live_measurement.py` | `CI-FAST-THEN-FULL-20261227`（`todo`／`Antigravity`，含 `scripts/`；前置 `CI-FAST-THEN-FULL-20261227-DEV` 尚在 `in_progress`） | `CI-FAST-THEN-FULL-20261227` 目標為 CI 選案器腳本，非 RAGFlow 量測工具；與父卡同 owner `Antigravity` | **有 canonical 目錄 `write_scopes` 重疊**（`scripts/` 涵蓋本檔；但任務語意不重疊） | 與 `CI-FAST-THEN-FULL-20261227` 同屬 `Antigravity`；父卡恢復前由 Supervisor 確認該卡未正在修改本檔，並僅授予父卡單檔精確路徑 `scripts/ragflow_live_measurement.py` | 僅於第 1738、1793、1832 行顯式傳入 `require_index_change=False`，避免自動題庫混入正式 `ragflow_measurements` |
| `tests/test_ragflow_live_measurement.py` | 查詢所有非 `done` 任務（`in_progress`/`review`/`integrating`/`todo`/`backlog`/`blocked`），**無**任何任務 `write_scopes` 涵蓋此檔 | 無平行分支異動 | 無既有任務 `write_scopes` 重疊（待 Supervisor 寫入父卡 `write_scopes` 後生效） | **Phase 2**：由 Supervisor Action 2 寫入父卡精確單檔 `write_scopes` | 僅補齊三處呼叫皆顯式傳入 `require_index_change=False` 之 mock 斷言 |
| `tests/db/full_v1_voice/test_travel_gateway_pg.py` | 查詢所有非 `done` 任務，**無**任何任務 `write_scopes` 涵蓋此檔 | 無平行分支異動 | 無既有任務 `write_scopes` 重疊（待 Supervisor 寫入父卡 `write_scopes` 後生效） | **Phase 2**：由 Supervisor Action 2 寫入父卡精確單檔 `write_scopes` | 僅於第 536 行顯式傳入 `require_index_change=False` |
| `tests/db/full_v1_source_context/test_knowledge.py`（父卡既有目錄內） | **重疊兩卡**：父卡（`blocked`，含 `tests/db/full_v1_source_context/`）與 `FV1-RAG-ANSWER-QUALITY`（`in_progress`／`Claude`，明列本檔）；另 `FV1-UI-MERCHANT`（`backlog`，依賴父卡，含 `tests/db/full_v1_source_context/`） | `FV1-RAG-ANSWER-QUALITY` 遠端 `be5de781` 暫未改本檔 | **有 canonical `write_scopes` 重疊**（與 `in_progress` 的 `FV1-RAG-ANSWER-QUALITY` 重疊） | **Phase 1**：`FV1-RAG-ANSWER-QUALITY` 合併釋放 → **Phase 2**：父卡 `git merge origin/dev` 後僅改第 46 行顯式傳入 `require_index_change=False` → **Phase 3**：`FV1-UI-MERCHANT` 於父卡完成後開工 | 不修改 `knowledge.py` 檢索／判證邏輯，僅改第 46 行呼叫參數 |
| `tests/full_v1/source_context/test_question_bank.py`（父卡既有目錄內） | **重疊兩卡**：父卡（`blocked`，含 `tests/full_v1/source_context/`）與 `FV1-RAG-ANSWER-QUALITY`（`in_progress`／`Claude`，明列本檔） | `FV1-RAG-ANSWER-QUALITY` 遠端 `be5de781` **已修改**本檔 12 行（`test_production_author_and_existing_judge_fit_the_ports`、`test_hook_replay_recovers_formal_evidence_judge_timeout`） | **有實質檔案與 `write_scopes` 雙重衝突** | **Phase 1**：`FV1-RAG-ANSWER-QUALITY` 先合併至 `origin/dev` → **Phase 2**：父卡 `git merge origin/dev` 納入新判證輸出格式後再續修並交審 | 不得覆寫或還原 `FV1-RAG-ANSWER-QUALITY` 對 `judge_output(...)` 之修改 |

> [!NOTE]
> 以上 `FV1-UI-MERCHANT`（`backlog`）之 `depends_on` 已包含 `FV1-ONBOARD-AUTO-QUESTION-BANK-20261226`；其餘 `FV1-UI-WORKSPACE`、`FV1-UI-THREAD-CONTENT`、`FV1-UI-TRAVELER`、`FV1-UI-OPERATIONS`、`FV1-RETIRE-DUPLICATES` 皆在 `FV1-APP-SINGLE-ENTRY` 之後序列執行，只要將父卡列入 `FV1-APP-SINGLE-ENTRY` 的 `depends_on`，即可確保整條 `FV1-APP-*`／`FV1-UI-*`／`FV1-RETIRE-DUPLICATES` 鏈與父卡完全不重疊。

## Canonical Lifecycle / State Actions 與父卡恢復先決條件

### Orchestrator 機制與權限邊界（已讀碼核對）

- **為何本 worker 不可直接改寫父卡 `write_scopes`**：派工 worker 帶有 `ORCH_DISPATCH_TASK_ID` fence（見 `control_plane/tests/test_task_board_commands.py:279-285`），被禁止呼叫 `assign` 或操作跨卡狀態；這也是本卡不直接寫入父卡 `ai-status.json` 的硬限制。
- **為何合併本卡不會自動擴充父卡 `write_scopes`，也不會誤解阻父卡**：`ai_status.py` 的 `transition_after_merge`（`:753-775`）→ `apply_unblock_parent_resolution`（`:1305-1356`）只會寫回父卡的 `status`、`next` 與 `waiting_for`，**不會**修改 `write_scopes` 或 `depends_on`。本卡在機器真實狀態中已帶有 `resolved_parent_status="blocked"` 與 `resolved_parent_waiting_for="Codex2"`；合併本卡後父卡會安全維持 `blocked`。若任何整合腳本顯式傳入 `PARENT_STATUS`，在下方先決條件尚未滿足前，**必須維持 `PARENT_STATUS=blocked`**。
- **實際執行寫入的既有 Canonical State Actions**：不需另建 follow-up task；Supervisor 必須依序執行下列既有 `ai-status.sh` 命令（`command_assign` 見 `ai_status.py:1943-2015`、`command_resume_blocked` 見 `ai_status.py:2245-2300`）：

```bash
STATUS_CLI="/home/hsinping_hung_cctech_support_com/workspace/travel-ai-platform/.artifacts/releases/orchestrator-8817d0f51423e85b2d7dee305d22cb49b625bc70/tools/development-orchestrator/bin/ai-status.sh"

# Action 0：本 unblock 卡合併前，更新合併時會寫回父卡的 next（只改本卡 metadata，父卡處置維持 blocked）
AI_NAME=Supervisor \
  TASK_METADATA_JSON='{"resolved_parent_status":"blocked","resolved_parent_waiting_for":"Codex2","resolved_parent_next":"規劃已決議，父卡維持 blocked。待 VOICE-E2E-TRAVEL-01-DEV-71 與 FV1-RAG-ANSWER-QUALITY 皆 done 後，由 Supervisor 依決議文件執行 Action 2（寫入 14 條精確 write_scopes）與 Action 3（恢復為 todo）。文件：support/unblock/FV1-ONBOARD-AUTO-QUESTION-BANK-20261226/FV1-ONBOARD-AUTO-QUESTION-BANK-20261226-UNBLOCK-PLANNING-DECISION.md"}' \
  "$STATUS_CLI" assign FV1-ONBOARD-AUTO-QUESTION-BANK-20261226-UNBLOCK-PLANNING-DECISION Claude Codex2

# Action 1：本 unblock 卡合併後立即鎖定 depends_on 順序（父卡維持 blocked，此時尚未擴充 write_scopes）
AI_NAME=Supervisor \
  TASK_DEPENDS_ON_JSON='["FV1-ONBOARD-DYNAMIC-VERTICAL-20261226","FV1-ONBOARD-AUTO-QUESTION-BANK-20261226-DEV-2","VOICE-E2E-TRAVEL-01-DEV-71","FV1-RAG-ANSWER-QUALITY"]' \
  "$STATUS_CLI" assign FV1-ONBOARD-AUTO-QUESTION-BANK-20261226 Antigravity Codex2

AI_NAME=Supervisor \
  TASK_DEPENDS_ON_JSON='["VOICE-E2E-TRAVEL-01-DEV-71","FV1-ONBOARD-AUTO-QUESTION-BANK-20261226"]' \
  "$STATUS_CLI" assign FV1-APP-SINGLE-ENTRY Antigravity Codex

# Action 2：僅於 DEV-71 與 FV1-RAG-ANSWER-QUALITY 皆確認 status=done（已合併）後，寫入父卡 14 條精確 canonical write_scopes（原 9 條＋精確 5 條）
AI_NAME=Supervisor \
  TASK_METADATA_JSON='{"write_scopes":["services/source_context/","services/onboarding/","scripts/ragflow_holdout.py","specs/full_v1/source_context/","specs/full_v1/onboarding/","tests/full_v1/source_context/","tests/full_v1/onboarding/","tests/db/full_v1_source_context/","tests/db/full_v1_onboarding/","services/application/__main__.py","tests/full_v1/application/test_onboarding_question_bank_wiring.py","scripts/ragflow_live_measurement.py","tests/test_ragflow_live_measurement.py","tests/db/full_v1_voice/test_travel_gateway_pg.py"]}' \
  "$STATUS_CLI" assign FV1-ONBOARD-AUTO-QUESTION-BANK-20261226 Antigravity Codex2

# Action 3：以 ai-status.sh show 核對 Action 2 已落盤 14 條 write_scopes 後，將父卡自 blocked 恢復為 todo
# 不可帶 TASK_RESUME_HELPER_ID：本卡處置為 blocked，帶入會被 parent_resume_blocker 拒絕
AI_NAME=Supervisor \
  "$STATUS_CLI" resume-blocked FV1-ONBOARD-AUTO-QUESTION-BANK-20261226 todo "<見下方 PARENT_NEXT 內容>"
```

### 恢復父卡的 6 項強制先決條件

父卡 `FV1-ONBOARD-AUTO-QUESTION-BANK-20261226` 離開 `blocked` 之前，以下 6 項**缺一不可**：

1. 本卡 `FV1-ONBOARD-AUTO-QUESTION-BANK-20261226-UNBLOCK-PLANNING-DECISION` 完成獨審、CI 與合併（`status=done`）。
2. `VOICE-E2E-TRAVEL-01-DEV-71` 完成獨審、CI 與合併（`status=done`），釋放 `services/application/` 與 `tests/full_v1/application/`。
3. `FV1-RAG-ANSWER-QUALITY` 完成獨審、CI 與合併（`status=done`），釋放 `tests/db/full_v1_source_context/test_knowledge.py` 與 `tests/full_v1/source_context/test_question_bank.py`。
4. 確認 `FV1-APP-SINGLE-ENTRY` 尚未進入 `in_progress` 且其 `depends_on` 已含父卡（Action 1 完成），並確認 `CI-FAST-THEN-FULL-20261227` 未同時編輯 `scripts/ragflow_live_measurement.py`。
5. Action 2 的 `ai-status.sh assign` 已執行成功，且 `ai-status.sh show FV1-ONBOARD-AUTO-QUESTION-BANK-20261226` 可見完整 14 條精確 `write_scopes`（不含整個 `services/application/` 或 `tests/full_v1/application/`）。
6. Action 3 的 `ai-status.sh resume-blocked`（帶下方 `## PARENT_NEXT`，不帶 `TASK_RESUME_HELPER_ID`）已執行成功，父卡轉為 `todo`。

## 父卡核定修復邊界（Codex2 第 3 輪 F1）

父卡恢復後，須保留 PR #549（`bbe7b8f297d969def14f882efc96dd3f653a5593`）已發布歷史，**不得 rebase、amend 或 force-push**：先執行 `git merge origin/dev` 納入 PR #560（`FIX-PHONE-SHUTDOWN-RACE-20261227`）、`DEV-71` 與 `FV1-RAG-ANSWER-QUALITY`，再以新提交完成下列修復：

### (a) `ragflow_sync` 預設失敗封閉

- 在 [ragflow_sync.py](../../../services/source_context/ragflow_sync.py) 將 `reconcile_document_index`（候選 `bbe7b8f2` 行 `:3551-3574`）與 `withdraw_source_document`（`:4138-4161`）的預設參數改為 `require_index_change: bool = True`。
- 未提供 `on_index_change` 且未顯式傳入 `require_index_change=False` 時，必須在執行前拒絕，不得靜默回傳 `INDEXED` 或撤回完成。

### (b) 合法低階／純檢索量測呼叫端顯式退出

依 `origin/dev`（`41f83ca7`）核對，除父卡已修改之 onboarding 協調模組與 [test_question_bank.py](../../../tests/full_v1/source_context/test_question_bank.py)、`tests/db/full_v1_source_context/test_question_bank.py` 外，其餘直接呼叫 `reconcile_document_index`／`withdraw_source_document` 的位置皆屬低階同步測試或正式 RAGFlow 實測工具，須顯式傳入 `require_index_change=False`：

- [ragflow_live_measurement.py](../../../scripts/ragflow_live_measurement.py) 第 1738、1793、1832 行：依父卡界線「結果不得登錄為 `ragflow_measurements`」，正式 RAGFlow 實測工具必須顯式退出自動出題，避免自動題庫混入正式量測結果。
- [test_ragflow_live_measurement.py](../../../tests/test_ragflow_live_measurement.py)：補齊斷言上述三處呼叫皆顯式傳入 `require_index_change=False`。
- [test_travel_gateway_pg.py](../../../tests/db/full_v1_voice/test_travel_gateway_pg.py) 第 536 行。
- [test_knowledge.py](../../../tests/db/full_v1_source_context/test_knowledge.py) 第 46 行（父卡既有目錄範圍內，須待 `FV1-RAG-ANSWER-QUALITY` 合併後僅改該呼叫）。
- 父卡既有 scope 內的 [test_ragflow_sync_unit.py](../../../tests/full_v1/source_context/test_ragflow_sync_unit.py) 與 [test_ragflow_isolation.py](../../../tests/db/full_v1_source_context/test_ragflow_isolation.py)：低階同步案例顯式傳入 `require_index_change=False`，並補預設 `require_index_change=True` 失敗封閉回歸案例。

### (c) `services/application/__main__.py` 受管組裝接線

- 全倉非測試呼叫 `Onboarding(` 的位置**僅存** [\_\_main\_\_.py](../../../services/application/__main__.py) 第 132–133 行（位於 `create_dev_application` → `onboarding_command`，第 74–136 行；PR #560 僅改停機區段 14 行，未影響該區段）。
- 在 `create_dev_application` 新增選用關鍵字參數 `onboarding_runtime: ManagedOnboardingRuntime | None = None`，驗證型別並禁止未配置之 `Onboarding` 或繞過 `SourceIngestionDispatcher`；取代第 132–133 行每次請求重建 `Onboarding({})` 的寫法：
  - 當提供 `onboarding_runtime` 時，由應用組裝常駐持有 `Onboarding`／`OnboardingQuestionBank`／`SourceIngestionDispatcher`，並確保索引變動於交易外且連線 `IDLE` 時走受管派送路徑。
  - 當 `onboarding_runtime` 為 `None` 時，維持 [run_full_v1.py](../../../scripts/run_full_v1.py) 與既有非導入測試呼叫端的向後相容，但對需要題庫／索引派送的操作一律失敗封閉，不得靜默略過。
- 新增 `tests/full_v1/application/test_onboarding_question_bank_wiring.py`，經由 `create_dev_application(..., onboarding_runtime=...)` 驗證 `INDEXED`、`withdraw`、`replay` 自動產出 `FREEZE -> MEASURE`，以及未配置入口拒絕／失敗封閉。

## 範圍切分與後續接力（Scope Cut → `FV1-APP-SINGLE-ENTRY`）

1. 父卡 `FV1-ONBOARD-AUTO-QUESTION-BANK-20261226` **不得修改** [threads.py](../../../services/application/threads.py)、`services/application/http.py` 或 [run_full_v1.py](../../../scripts/run_full_v1.py)（`FIX-PHONE-SHUTDOWN-RACE-20261227` PR #560 已合併至 `origin/dev` `41f83ca7`，亦不得回退其停機修正）。
2. [threads.py](../../../services/application/threads.py) 中 `create_application` 的正式受管導入接線，以及遷移／淘汰 `__main__.py` 重複組裝，統一由既有 P0 卡 `FV1-APP-SINGLE-ENTRY` 在 `DEV-71` 與父卡**皆合併後**承接（透過上方 Action 1 將父卡加入 `FV1-APP-SINGLE-ENTRY` 的 `depends_on`）。
3. `FV1-APP-SINGLE-ENTRY` 接通受管導入時，**必須**注入 `ManagedOnboardingRuntime` 並透過 `SourceIngestionDispatcher` 派送來源索引／撤回／重播，不得退回 `Onboarding({})` 或以 `require_index_change=False` 繞過正式管線。
4. 自動題庫之獨立來源標示、禁止登錄為 `ragflow_measurements`、以及正式驗收比較頁維持原規定，本決議不修改任何正式驗收條件（見 [question-bank.md](../../../specs/full_v1/source_context/question-bank.md)）。

## 驗收與證據對照（AI Collaboration Guide §0.7）

依據 [AI_COLLABORATION_GUIDE.md](../../../AI_COLLABORATION_GUIDE.md) §0.7。本任務為純規劃決議文件交付，**不修改產品程式碼**，產品前後重現欄位依規定標示不適用並說明原因。本表逐項對應退修 F1 與本卡 brief 的全部 **6 項** `acceptance` 原文（不可合併省略）。

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| F1（`ca3be877` 退修，`Codex2`）：`write_scopes` 衝突誤判、無可執行落盤動作與 §0.7 漏項 | 本檔「決議摘要」「逐路徑 Scope Owner」「Canonical Lifecycle / State Actions」及本表；`ai_status.py` `:753-775`、`:1305-1356`、`:1943-2015`、`:2245-2300`；`DEV-71`、`FV1-APP-SINGLE-ENTRY`、`FV1-RAG-ANSWER-QUALITY`、`CI-FAST-THEN-FULL-20261227`、`DEV-72` 之 `show` | `ca3be877` 誤稱 5 路徑「無檔案衝突」且僅寫未指派 Supervisor 人工處理、漏映 6 項 acceptance → 新版明確撤回並行建議，逐路徑列出 canonical `write_scopes` 重疊與 Phase 1→2→3 順序，提供可執行 `ai-status.sh assign`/`resume-blocked` 與 6 項先決條件，並補齊 6 項 acceptance 逐列對照 | `ai-status.sh show` 核對相關 7 卡、`git diff --stat origin/dev...origin/claude/voice-e2e-travel-01-dev-71`、`git diff --stat origin/dev...origin/claude/fv1-rag-answer-quality`、`git diff 32a9357c..origin/dev -- services/application/`（皆 exit 0）；本檔新提交之 `validate_repository.py`、`check_secret_hygiene.py`、`git diff --check origin/dev..HEAD` 見交付紀錄 | 本 worker 受 `ORCH_DISPATCH_TASK_ID` fence 限制，未執行跨卡 `assign`/`resume-blocked`；實際狀態寫入待本卡合併及前置完成後由 Supervisor 執行 |
| 接手核對：Action 3 無法執行、舊 `next` 會寫回父卡 | 本檔「接手核對」、Action 0、Action 3、先決條件 6；`control_plane/domain/unblock_resolution.py:18-44`、`ai_status.py:1305-1356`、`:2245-2300` | 以看板上的本卡與父卡資料呼叫正式 `parent_resume_blocker`（僅在記憶體中將本卡設為 `done`，並補上完成時間）：處置 `blocked` 回傳 `helper keeps parent blocked` → Action 3 不帶 `TASK_RESUME_HELPER_ID`，不經此檢查 | 派工器版本 `8817d0f5` 的唯讀 probe（exit 0，未寫入看板） | 未實際執行 `resume-blocked`；Action 0 待 Supervisor 於合併前執行 |
| Acceptance 1: `Resolve or route the missing product/contract decision through canonical planning artifacts` | 父卡 PR #549 `bbe7b8f2` 退修 F1；本檔「決議摘要」「父卡核定修復邊界」；[ragflow_sync.py](../../../services/source_context/ragflow_sync.py)、[\_\_main\_\_.py](../../../services/application/__main__.py)、[ragflow_live_measurement.py](../../../scripts/ragflow_live_measurement.py) | 純規劃文件，不適用產品前後重現；已決議 `ragflow_sync` 預設 `require_index_change=True`、低階／量測顯式退出、`__main__.py` 注入 `ManagedOnboardingRuntime`、並將 `threads.py` 接線路由至 `FV1-APP-SINGLE-ENTRY` | `git show origin/dev:services/application/__main__.py`（`:74-136`）、`git grep -n "reconcile_document_index\|withdraw_source_document" origin/dev -- scripts/ragflow_live_measurement.py tests/db/full_v1_voice/test_travel_gateway_pg.py tests/db/full_v1_source_context/test_knowledge.py`（皆 exit 0）；`validate_repository.py`、`check_secret_hygiene.py`、`git diff --check` | 尚未執行父卡產品修復實作、PG16 回歸與真實 RAGFlow／模型 |
| Acceptance 2: `Record the decision` | 本檔 `support/unblock/FV1-ONBOARD-AUTO-QUESTION-BANK-20261226/FV1-ONBOARD-AUTO-QUESTION-BANK-20261226-UNBLOCK-PLANNING-DECISION.md`「決議摘要」「逐路徑 Scope Owner」「父卡核定修復邊界」 | 純文件記錄，不適用產品前後重現；已將序列化決議、撤回前版誤判原因、14 條精確 `write_scopes` 與 6 項恢復先決條件落盤於 canonical artifact | `python3 scripts/validate_repository.py`、`python3 scripts/check_secret_hygiene.py`、`git diff --check origin/dev..HEAD`（交付前重跑並核對 exit 0） | 尚未將決議套用至父卡產品分支或機器狀態 |
| Acceptance 3: `scope cut` | 本檔「範圍切分與後續接力（Scope Cut → `FV1-APP-SINGLE-ENTRY`）」及「逐路徑 Scope Owner」表格 | 純規劃文件，不適用產品前後重現；明確切定父卡禁止修改 `threads.py`、`http.py`、`booking.py`、`decisions.py`、`refunds.py`、`run_full_v1.py`，亦不得擴張至整個 `services/application/` 或 `tests/full_v1/application/` | `ai-status.sh show FV1-APP-SINGLE-ENTRY`、`ai-status.sh show VOICE-E2E-TRAVEL-01-DEV-71`、`git diff --stat 32a9357c..origin/dev -- services/application/`（exit 0） | `FV1-APP-SINGLE-ENTRY` 尚未開工，其 `depends_on` 增補待 Supervisor 執行 Action 1 |
| Acceptance 4: `or explicit follow-up needed by the parent task` | 本檔「Canonical Lifecycle / State Actions 與父卡恢復先決條件」（Action 1–3）及「範圍切分與後續接力」 | 純規劃文件，不適用產品前後重現；明確記錄不另建新 task 寫 scope，由既有 `ai-status.sh assign`（Action 1 鎖依賴、Action 2 寫 14 條 `write_scopes`）＋ `resume-blocked`（Action 3）落盤，並路由 `create_application` 接線至既有 P0 卡 `FV1-APP-SINGLE-ENTRY` | `ai_status.py` `:753-775`、`:1305-1356`、`:1943-2015`、`:2245-2300`；`control_plane/tests/test_task_board_commands.py:279-285`（靜態核對） | 實際 `assign`／`resume-blocked` 命令尚未執行（受 worker fence 限制且須待 `DEV-71`、`FV1-RAG-ANSWER-QUALITY` 完成後才可執行 Action 2–3） |
| Acceptance 5: `Produce task-scoped commit/push/PR evidence for any canonical change` | 本檔新提交（保留 `ca3be877` 線性歷史，不 rebase／amend／force-push），分支 `antigravity2/fv1-onboard-auto-question-bank-20261226-unblock-planning-decision`，既有 PR #558 | 舊候選 `ca3be877` 已推送且 PR #558 開立；新修正提交於 `ca3be877` 之上，僅修改本單一 artifact | 本機 commit SHA、push 結果、遠端 SHA 與 PR #558 狀態一律如實記錄於本卡 machine truth（`handoff` 或 `blocker`），不在此預填尚未發生的推送結果 | `Antigravity2` 的環境無推送權限，`e4bd6c91` 當時未推送；由接手的 `Claude` 連同後續修正提交以一般推送送出。`ca3be877` 的 CI 不適用於新版 |
| Acceptance 6: `Update the parent task with the concrete unblocked next step` | 本檔 `## PARENT_NEXT` 及本卡既有的 `resolved_parent_status="blocked"`、`resolved_parent_waiting_for="Codex2"`；`ai_status.py:1305-1356` | 受跨卡 worker fence 與「須先等 `DEV-71`／`FV1-RAG-ANSWER-QUALITY` 完成」限制，本 worker 不直接寫入父卡 `ai-status.json` | 已於本檔備妥可執行的 Action 1–3 與 `## PARENT_NEXT`；合併本卡時父卡安全維持 `blocked`，不提前誤開工 | 父卡實際 `next`／`write_scopes`／`depends_on`／`status` 更新待本卡合併及前置條件達成後由 Supervisor 執行 Action 1–3 |

## PARENT_NEXT

> [!IMPORTANT]
> 本卡合併時，請保持父卡 `FV1-ONBOARD-AUTO-QUESTION-BANK-20261226` 為 `blocked`（本卡已設 `resolved_parent_status="blocked"`、`resolved_parent_waiting_for="Codex2"`；若整合流程帶入 `PARENT_STATUS`，仍必須為 `blocked`）。
> 請 Supervisor 於合併前執行 Action 0，合併後依序執行本檔 Action 1（鎖定父卡與 `FV1-APP-SINGLE-ENTRY` 的 `depends_on`），並**僅於** `VOICE-E2E-TRAVEL-01-DEV-71` 與 `FV1-RAG-ANSWER-QUALITY` 皆 `status=done` 且全部 6 項先決條件達成後，才執行 Action 2（寫入 14 條精確 `write_scopes`）與 Action 3（`resume-blocked` 轉為 `todo`）。

確認 6 項先決條件及 Action 1–2 完成後，寫入父卡 `FV1-ONBOARD-AUTO-QUESTION-BANK-20261226` 的 `next`：

`規劃決議已核定並完成序列化釋放（見 support/unblock/FV1-ONBOARD-AUTO-QUESTION-BANK-20261226/FV1-ONBOARD-AUTO-QUESTION-BANK-20261226-UNBLOCK-PLANNING-DECISION.md；DEV-71 與 FV1-RAG-ANSWER-QUALITY 已合併，14 條精確 write_scopes 已落盤）。保留 PR #549（bbe7b8f2）歷史，不得 rebase/amend/force-push：先 git merge origin/dev 納入 PR #560、DEV-71 與 FV1-RAG-ANSWER-QUALITY，再以新提交修復：(1) services/source_context/ragflow_sync.py 的 reconcile_document_index 與 withdraw_source_document 預設改為 require_index_change=True（失敗封閉）；(2) scripts/ragflow_live_measurement.py:1738,1793,1832（正式實測工具，不得混入自動題庫）、tests/db/full_v1_voice/test_travel_gateway_pg.py:536、tests/db/full_v1_source_context/test_knowledge.py:46 及既有低階同步測試顯式傳入 require_index_change=False，並在 tests/test_ragflow_live_measurement.py 補斷言；(3) services/application/__main__.py 的 create_dev_application 注入選用 onboarding_runtime: ManagedOnboardingRuntime | None = None 常駐持有（未配置時對需題庫／索引派送操作失敗封閉，保留 #560 停機邏輯），補 tests/full_v1/application/test_onboarding_question_bank_wiring.py 經此入口驗證 INDEXED/withdraw/replay 自動產出 FREEZE -> MEASURE；(4) 不得修改 services/application/threads.py、http.py、booking.py、decisions.py、refunds.py 或 scripts/run_full_v1.py，create_application 正式受管導入接線交 FV1-APP-SINGLE-ENTRY 於本卡合併後承接。完成驗證並推送新 SHA 後重交 Codex2 獨立審查。`
