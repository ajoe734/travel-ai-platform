# FV1-ONBOARD-AUTO-QUESTION-BANK-20261226 的規劃與範圍切分決議

日期：`2026-12-27`｜任務：`FV1-ONBOARD-AUTO-QUESTION-BANK-20261226-UNBLOCK-PLANNING-DECISION`｜Owner：`Claude`（接手；`ca3be877`、`e4bd6c91` 作者為 `Antigravity2`）｜Reviewer：`Codex2`｜核對時 `origin/dev`：`5c6a52217298b286666e2f057cb30788bb0873c5`｜PR #558

前版候選與退修：`ca3be877e8fbc5e8d74eb1e76e564e097b7b4d75`（F1）、`8ad51e1536bbf4930073d23808291af50d54157b`（F2）。

父任務：`FV1-ONBOARD-AUTO-QUESTION-BANK-20261226`（PR #549，候選 `bbe7b8f297d969def14f882efc96dd3f653a5593`，目前 `status=blocked`、`waiting_for=Codex2`；因 `Codex2` 第 3 輪退修指出 `ragflow_sync` 預設允許略過自動題庫通知，且正式呼叫端未接線受管派送器）。

## 決議摘要

1. **父卡維持 `blocked`**，直到下列三張卡都 `status=done` 並釋放目錄。之後才擴充五個精確路徑，再復工：
   - `VOICE-E2E-TRAVEL-01-DEV-71`：釋放 `services/application/`、`tests/full_v1/application/`。
   - `FV1-RAG-ANSWER-QUALITY`：釋放判證與知識檢索的檔案，含共用測試。
   - `CI-FAST-THEN-FULL-20261227`（CI 母卡）：釋放 `scripts/`。只完成子卡 `CI-FAST-THEN-FULL-20261227-DEV` 不算釋放。
2. **父卡相依共五項**：原有四項全部保留，加上 `CI-FAST-THEN-FULL-20261227`。看板已讀回這五項（見「現況核對」）。
3. **五個新增路徑一次擴充，不放寬**：父卡 `write_scopes` 由原九條變成十四條，不取得整個 `services/application/`、`tests/full_v1/application/` 或 `scripts/`。
4. **`FV1-APP-SINGLE-ENTRY` 及其下游維持原順序**，在父卡之後。`create_application` 的正式受管導入接線仍由 `FV1-APP-SINGLE-ENTRY` 承接。
5. **不另開寫入 scope 的後續卡**，由 Supervisor 以既有狀態操作執行。

撤回的前版判斷：

- `ca3be877` 稱五個新增路徑「無檔案衝突」，可立即並行。這與 `write_scopes` 不符，已撤回。
- `8ad51e15` 已看到 CI 母卡的 `scripts/` 涵蓋 `scripts/ragflow_live_measurement.py`，卻以「同一 owner、確認未同時編輯」處理。目錄保留只能靠相依順序或釋放解除，已撤回。該版也漏列同一目錄涵蓋的父卡原有路徑 `scripts/ragflow_holdout.py`。

代價：等待 `DEV-71` 與 `FV1-RAG-ANSWER-QUALITY` 不會延後 `VOICE-E2E-TRAVEL-01-DEV-72`，因為它本來就依賴這兩張卡。`CI-FAST-THEN-FULL-20261227` 則是新增的等待，會經由父卡傳到 `FV1-APP-SINGLE-ENTRY` 整條下游與 `DEV-72`。若日後要縮短，須由 Supervisor 先縮窄並讀回 CI 母卡的 `scripts/` 保留，再修訂本決議。

## 現況核對

讀取時間約 `2026-12-27T04:10Z`，來源為看板、`git ls-remote` 與 `origin/dev`。

- **父卡相依五項已生效**：`FV1-ONBOARD-DYNAMIC-VERTICAL-20261226`（`done`）、`FV1-ONBOARD-AUTO-QUESTION-BANK-20261226-DEV-2`（`done`）、`VOICE-E2E-TRAVEL-01-DEV-71`（`in_progress`）、`FV1-RAG-ANSWER-QUALITY`（`in_progress`）、`CI-FAST-THEN-FULL-20261227`（`todo`）。這是讀回看板的結果，寫入者不是本 worker。
- **`FV1-APP-SINGLE-ENTRY` 相依已生效**：`VOICE-E2E-TRAVEL-01-DEV-71`、`FV1-ONBOARD-AUTO-QUESTION-BANK-20261226`，狀態 `backlog`。
- **父卡 `write_scopes` 仍為原九條**，五個新增路徑尚未寫入。
- **三欄尚未一致，合併前必須處理**：本卡 `resolved_parent_status`、`resolved_parent_waiting_for` 與父卡相同（`blocked`、`Codex2`），但 `resolved_parent_next` 是舊版，沒有 `CI-FAST-THEN-FULL-20261227`，與父卡現行 `next` 不同。直接合併會用舊文字蓋掉父卡的完整盤點，處理方式見 Action 0。
- **分支差異**：`DEV-71`（`2c7beff2`）改 22 檔，沒有改 `__main__.py`；`FV1-RAG-ANSWER-QUALITY`（`51725956`）改 9 檔，含 `tests/full_v1/source_context/test_question_bank.py`。分支差異只供合併參考，不作為解除保留的依據。

## 目錄保留的全面比對

看板共有 17 張未結案卡，本節比對父卡以外的 16 張，以各卡 `write_scopes` 對照父卡十四條範圍，任一方向的目錄包含都算重疊。結果可用「可重跑的檢查」重現。

### 五個新增路徑

| 路徑 | 上游，須先 `done` 並釋放 | 下游，在父卡之後 | 父卡的修改邊界 |
| --- | --- | --- | --- |
| `services/application/__main__.py` | `VOICE-E2E-TRAVEL-01-DEV-71`（`services/application/`） | `FV1-APP-SINGLE-ENTRY` 至 `FV1-RETIRE-DUPLICATES` 共七張（`services/application/`） | 只改 `create_dev_application`／`onboarding_command` 的注入，不動 PR #560 停機邏輯與其他應用檔 |
| `tests/full_v1/application/test_onboarding_question_bank_wiring.py`（新檔） | `VOICE-E2E-TRAVEL-01-DEV-71`（`tests/full_v1/application/`） | 同上七張（`tests/full_v1/application/`） | 只新增此檔，不改該目錄既有測試 |
| `scripts/ragflow_live_measurement.py` | `CI-FAST-THEN-FULL-20261227`（`scripts/`） | 無 | 只在三處呼叫傳入 `require_index_change=False` |
| `tests/test_ragflow_live_measurement.py` | 無重疊 | 無 | 只補上述三處的斷言 |
| `tests/db/full_v1_voice/test_travel_gateway_pg.py` | 無重疊 | 無 | 只在第 536 行傳入 `require_index_change=False` |

後兩檔沒有保留衝突，仍與其他三檔一次擴充，避免父卡只取得部分範圍就復工。

### 父卡原有路徑的重疊

| 父卡原有路徑 | 重疊的卡與檔案 | 順序 |
| --- | --- | --- |
| `scripts/ragflow_holdout.py` | `CI-FAST-THEN-FULL-20261227`（`scripts/`） | 上游，父卡等待釋放 |
| `services/source_context/` | `FV1-RAG-ANSWER-QUALITY`：`evidence_judge.py`、`knowledge.py` | 上游，父卡等待釋放 |
| `specs/full_v1/source_context/` | `FV1-RAG-ANSWER-QUALITY`：`knowledge.md` | 上游，父卡等待釋放 |
| `tests/full_v1/source_context/` | `FV1-RAG-ANSWER-QUALITY`：`test_evidence_judge.py`、`test_knowledge.py`、`test_question_bank.py` | 上游。父卡合併 `origin/dev` 時保留其 `judge_output(...)` 修改 |
| `tests/db/full_v1_source_context/` | `FV1-RAG-ANSWER-QUALITY`：`test_knowledge.py`；`FV1-UI-MERCHANT`：整個目錄 | 前者上游，後者下游 |
| `specs/full_v1/onboarding/`、`tests/db/full_v1_onboarding/` | `FV1-UI-MERCHANT`：同名目錄 | 下游 |

`services/onboarding/` 與 `tests/full_v1/onboarding/` 沒有其他未結案卡保留。

### 執行順序

```text
VOICE-E2E-TRAVEL-01-DEV-71 ────────────────────────────────┐
FV1-RAG-ANSWER-QUALITY ────────────────────────────────────┤
CI-FAST-THEN-FULL-20261227-DEV → CI-FAST-THEN-FULL-20261227 ┤
                                                          ↓
              FV1-ONBOARD-AUTO-QUESTION-BANK-20261226（擴充五檔後復工）
                                                          ↓
FV1-APP-SINGLE-ENTRY → FV1-UI-WORKSPACE → FV1-UI-THREAD-CONTENT → FV1-UI-TRAVELER
  → FV1-UI-MERCHANT → FV1-UI-OPERATIONS → FV1-RETIRE-DUPLICATES → VOICE-E2E-TRAVEL-01-DEV-72
```

三張上游卡彼此沒有由本決議新增的順序。`FV1-RAG-ANSWER-QUALITY` 的 `scripts/evidence_judge_measurement.py` 也在 CI 母卡的 `scripts/` 內，這項重疊不涉及父卡，由 Supervisor 另行安排。以下未結案卡與父卡十四條範圍沒有重疊：`VOICE-E2E-TRAVEL-01`、`VOICE-E2E-TRAVEL-01-DEV-72`、`CI-FAST-THEN-FULL-20261227-DEV`、`ORCH-SCRATCH-PYTEST-FIXTURES-20261227`、`FV1-UI-TRAVELER-DEV-2` 與本卡。

## Supervisor 執行動作與先決條件

### 機制與權限（依派工器 `8817d0f5` 原始碼）

- 派工 worker 不能執行 `assign`，也不能改其他卡（`control_plane/tests/test_task_board_commands.py:279-287`）。以下動作全由 Supervisor 執行，本 worker 沒有執行任何一項。
- 本卡合併時，`transition_after_merge`（`ai_status.py:753-775`）呼叫 `apply_unblock_parent_resolution`（`:1305-1356`），把本卡 `resolved_parent_*` 寫入父卡的 `status`、`next`、`waiting_for`，不改 `write_scopes` 或 `depends_on`。處置為 `blocked` 時會另新增一筆開啟的阻塞，原阻塞不會關閉。
- `resume-blocked`（`:2245-2300`）不檢查 `depends_on` 或 `write_scopes`，並會關閉父卡所有開啟的阻塞，所以先決條件須在執行前核對。派工時另有 `dependencies_satisfied`（`dispatch_policy.py:127-147`）檢查相依。
- `resume-blocked` 帶 `TASK_RESUME_HELPER_ID` 時會呼叫 `parent_resume_blocker`（`unblock_resolution.py:18-44`），因本卡處置是 `blocked` 而拒絕，因此 Action 3 不帶該變數。

### Action 0：本卡合併前，重新同步三欄

由 Supervisor 用管理工具的 `preserve_parent`，從父卡**當下**的 `status`、`waiting_for`、`next` 重新寫入本卡 `resolved_parent_*`。本文件不提供可貼上的 `next` 文字，避免用舊字串覆寫父卡盤點。父卡 `next` 之後若再變動，須在合併前重做。

以下讀回檢查須輸出 `True`。`2026-12-27T04:10Z` 的結果是 `False`，差異在 `next`：

```bash
python3 - <<'PY'
import json
root = "/home/hsinping_hung_cctech_support_com/workspace/travel-ai-platform/"
tasks = {t["id"]: t for t in json.load(open(root + "ai-status.json"))["tasks"]}
parent = tasks["FV1-ONBOARD-AUTO-QUESTION-BANK-20261226"]
helper = tasks["FV1-ONBOARD-AUTO-QUESTION-BANK-20261226-UNBLOCK-PLANNING-DECISION"]
print(all(parent.get(k) == helper.get("resolved_parent_" + k) for k in ("status", "waiting_for", "next")))
PY
```

### Action 1：核對相依（已生效，只在讀回缺項時補寫）

`PARENT_OWNER`、`PARENT_REVIEWER`、`APP_OWNER`、`APP_REVIEWER` 填執行當下讀回的值，不藉此改派。

```bash
STATUS_CLI="/home/hsinping_hung_cctech_support_com/workspace/travel-ai-platform/.artifacts/releases/active/tools/development-orchestrator/bin/ai-status.sh"

AI_NAME=Supervisor \
  TASK_DEPENDS_ON_JSON='["FV1-ONBOARD-DYNAMIC-VERTICAL-20261226","FV1-ONBOARD-AUTO-QUESTION-BANK-20261226-DEV-2","VOICE-E2E-TRAVEL-01-DEV-71","FV1-RAG-ANSWER-QUALITY","CI-FAST-THEN-FULL-20261227"]' \
  "$STATUS_CLI" assign FV1-ONBOARD-AUTO-QUESTION-BANK-20261226 "$PARENT_OWNER" "$PARENT_REVIEWER"

AI_NAME=Supervisor \
  TASK_DEPENDS_ON_JSON='["VOICE-E2E-TRAVEL-01-DEV-71","FV1-ONBOARD-AUTO-QUESTION-BANK-20261226"]' \
  "$STATUS_CLI" assign FV1-APP-SINGLE-ENTRY "$APP_OWNER" "$APP_REVIEWER"
```

### Action 2：擴充五檔（先決條件 1–5 成立後）

`NEW_OWNER` 須有推送權，且未在同一缺陷失敗；`NEW_REVIEWER` 須為異家且未參與實作。由 Supervisor 依當時資格選定。

```bash
AI_NAME=Supervisor \
  TASK_METADATA_JSON='{"write_scopes":["services/source_context/","services/onboarding/","scripts/ragflow_holdout.py","specs/full_v1/source_context/","specs/full_v1/onboarding/","tests/full_v1/source_context/","tests/full_v1/onboarding/","tests/db/full_v1_source_context/","tests/db/full_v1_onboarding/","services/application/__main__.py","tests/full_v1/application/test_onboarding_question_bank_wiring.py","scripts/ragflow_live_measurement.py","tests/test_ragflow_live_measurement.py","tests/db/full_v1_voice/test_travel_gateway_pg.py"]}' \
  "$STATUS_CLI" assign FV1-ONBOARD-AUTO-QUESTION-BANK-20261226 "$NEW_OWNER" "$NEW_REVIEWER"
```

### Action 3：復工（先決條件 1–6 成立後）

`PARENT_NEXT_TEXT` 依 `## PARENT_NEXT` 由父卡當下的 `next` 整理，不帶 `TASK_RESUME_HELPER_ID`。

```bash
AI_NAME=Supervisor \
  "$STATUS_CLI" resume-blocked FV1-ONBOARD-AUTO-QUESTION-BANK-20261226 todo "$PARENT_NEXT_TEXT"
```

### 恢復父卡的 6 項先決條件

缺一不可：

1. 本卡完成獨審、同版 CI 與合併（`done`）；合併前 Action 0 讀回為 `True`，合併後父卡仍為 `blocked`，原阻塞與完整盤點仍在。
2. `VOICE-E2E-TRAVEL-01-DEV-71` 為 `done`，釋放 `services/application/` 與 `tests/full_v1/application/`。
3. `FV1-RAG-ANSWER-QUALITY` 為 `done`，釋放判證、知識檢索與共用測試檔。
4. `CI-FAST-THEN-FULL-20261227` 母卡為 `done`，釋放 `scripts/`。
5. 父卡五項相依與 `FV1-APP-SINGLE-ENTRY` 兩項相依讀回完整，`FV1-APP-SINGLE-ENTRY` 尚未開工，且重跑下方檢查沒有 `UNORDERED`。期間新增的卡也在比對範圍內。
6. Action 2 已執行，`show` 讀回父卡十四條 `write_scopes`，與 Action 2 逐條相同。

### 可重跑的檢查

腳本解析文件內 Action 1 的父卡相依與 Action 2 的十四條範圍，再與看板全部未結案卡比對。只讀取，不寫入看板。每張重疊的卡必須是父卡的上游或下游，否則列為 `UNORDERED` 並以退出碼 1 結束；文件相依與看板不同，或相依成環，也會失敗。在專案根目錄執行，`WORKTREE` 代表目前檔案，也可改填提交 SHA。

```bash
python3 - 8ad51e15 WORKTREE <<'PY'
import json, re, subprocess, sys
ROOT = "/home/hsinping_hung_cctech_support_com/workspace/travel-ai-platform/"
P = "FV1-ONBOARD-AUTO-QUESTION-BANK-20261226"
DOC = f"support/unblock/{P}/{P}-UNBLOCK-PLANNING-DECISION.md"
TASKS = {t["id"]: t for t in json.load(open(ROOT + "ai-status.json"))["tasks"]}

def hit(a, b):
    a, b = a.rstrip("/"), b.rstrip("/")
    return a == b or a.startswith(b + "/") or b.startswith(a + "/")

def upstream(card, deps, seen=None):
    seen = set() if seen is None else seen
    for d in deps.get(card, []):
        if d not in seen:
            seen.add(d)
            upstream(d, deps, seen)
    return seen

failed = False
for ref in sys.argv[1:]:
    text = open(DOC).read() if ref == "WORKTREE" else subprocess.check_output(["git", "show", f"{ref}:{DOC}"], text=True)
    want = json.loads(re.search(r"TASK_DEPENDS_ON_JSON='(\[[^']*\])' \\\n[^\n]*assign " + P + " ", text)[1])
    scopes = json.loads(re.search(r"TASK_METADATA_JSON='(\{\"write_scopes\"[^']*\})'", text)[1])["write_scopes"]
    deps = {k: t.get("depends_on") or [] for k, t in TASKS.items()}
    deps[P] = want
    up, bad = upstream(P, deps), []
    same = want == TASKS[P]["depends_on"]
    print(f"== {ref}: deps={len(want)} scopes={len(scopes)} cycle={P in up} board_deps_equal={same}")
    for k, t in TASKS.items():
        if t["status"] == "done" or k == P:
            continue
        paths = [s for s in scopes if any(hit(s, w) for w in t.get("write_scopes") or [])]
        order = "upstream" if k in up else "downstream" if P in upstream(k, deps) else "UNORDERED"
        print(f"{order if paths else 'no-overlap':<11}{t['status']:<12}{k} {paths}")
        if paths and order == "UNORDERED":
            bad.append(k)
    print("UNORDERED:", bad)
    failed |= bool(bad) or P in up or not same
sys.exit(failed)
PY
```

## 父卡核定修復邊界（Codex2 第 3 輪 F1）

父卡恢復後，須保留 PR #549（`bbe7b8f297d969def14f882efc96dd3f653a5593`）已發布歷史，**不得 rebase、amend 或 force-push**：先執行 `git merge origin/dev` 納入 PR #560（`FIX-PHONE-SHUTDOWN-RACE-20261227`）、`DEV-71`、`FV1-RAG-ANSWER-QUALITY` 與 `CI-FAST-THEN-FULL-20261227`，再以新提交完成下列修復：

### (a) `ragflow_sync` 預設失敗封閉

- 在 [ragflow_sync.py](../../../services/source_context/ragflow_sync.py) 將 `reconcile_document_index`（候選 `bbe7b8f2` 行 `:3551-3574`）與 `withdraw_source_document`（`:4138-4161`）的預設參數改為 `require_index_change: bool = True`。
- 未提供 `on_index_change` 且未顯式傳入 `require_index_change=False` 時，必須在執行前拒絕，不得靜默回傳 `INDEXED` 或撤回完成。

### (b) 合法低階／純檢索量測呼叫端顯式退出

依 `origin/dev`（`5c6a5221`）核對，除父卡已修改之 onboarding 協調模組與 [test_question_bank.py](../../../tests/full_v1/source_context/test_question_bank.py)、`tests/db/full_v1_source_context/test_question_bank.py` 外，其餘直接呼叫 `reconcile_document_index`／`withdraw_source_document` 的位置皆屬低階同步測試或正式 RAGFlow 實測工具，須顯式傳入 `require_index_change=False`：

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
2. [threads.py](../../../services/application/threads.py) 中 `create_application` 的正式受管導入接線，以及遷移／淘汰 `__main__.py` 重複組裝，統一由既有 P0 卡 `FV1-APP-SINGLE-ENTRY` 在 `DEV-71` 與父卡**皆合併後**承接（`FV1-APP-SINGLE-ENTRY` 的 `depends_on` 已含這兩張卡，見「現況核對」）。
3. `FV1-APP-SINGLE-ENTRY` 接通受管導入時，**必須**注入 `ManagedOnboardingRuntime` 並透過 `SourceIngestionDispatcher` 派送來源索引／撤回／重播，不得退回 `Onboarding({})` 或以 `require_index_change=False` 繞過正式管線。
4. 自動題庫之獨立來源標示、禁止登錄為 `ragflow_measurements`、以及正式驗收比較頁維持原規定，本決議不修改任何正式驗收條件（見 [question-bank.md](../../../specs/full_v1/source_context/question-bank.md)）。

## 驗收與證據對照（AI Collaboration Guide §0.7）

依據 [AI_COLLABORATION_GUIDE.md](../../../AI_COLLABORATION_GUIDE.md) §0.7。本卡只交付規劃文件，**不修改產品程式碼**，產品前後重現不適用；規劃缺漏則以上方檢查比對新舊版本。候選 SHA、推送與 CI 結果記於 `handoff`，不在此預填。

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| F1（`ca3be877` 退修）：`write_scopes` 衝突誤判、沒有可執行的狀態動作、§0.7 漏項 | 「決議摘要」「目錄保留的全面比對」「Supervisor 執行動作與先決條件」及本表；`ai_status.py:1943-2015`、`:2245-2300` | `ca3be877` 稱五個路徑「無檔案衝突」→ 逐路徑列出保留者與上下游，並有 Action 0–3、六項先決條件、六項 acceptance 逐列對照 | 「可重跑的檢查」對本版 exit 0 | `ca3be877` 沒有可解析的 Action 區塊，不能用同一腳本執行，採文件核對 |
| F2（`8ad51e15` 退修）：`scripts/ragflow_live_measurement.py` 落在 CI 母卡的 `scripts/` 內，未建立順序 | 「決議摘要」1–2、「五個新增路徑」、Action 1–3、先決條件 4–5、`## PARENT_NEXT` | `8ad51e15`：相依 4 項，`UNORDERED: ['CI-FAST-THEN-FULL-20261227']`，漏列 `scripts/ragflow_holdout.py` 與 `scripts/ragflow_live_measurement.py`，exit 1 → 本版：相依 5 項且與看板相同，無環，`UNORDERED: []`，exit 0 | 「可重跑的檢查」，Python 3，`2026-12-27` 看板 | 結果取決於執行當下的看板；復工前須重跑（先決條件 5） |
| Acceptance 1: `Resolve or route the missing product/contract decision through canonical planning artifacts` | 「決議摘要」「父卡核定修復邊界」；[ragflow_sync.py](../../../services/source_context/ragflow_sync.py)、[\_\_main\_\_.py](../../../services/application/__main__.py)、[ragflow_live_measurement.py](../../../scripts/ragflow_live_measurement.py) | 不適用產品重現；已決議預設 `require_index_change=True`、低階與量測顯式退出、`__main__.py` 注入受管元件，`create_application` 接線交 `FV1-APP-SINGLE-ENTRY` | `git grep -n "reconcile_document_index\|withdraw_source_document" origin/dev -- '*.py'` 與 `git show origin/dev:services/application/__main__.py`（`5c6a5221`，exit 0），行號仍為 1738、1793、1832、536、46 及 132–133 | 未執行父卡產品修復、PG 回歸、真實 RAGFlow 或模型 |
| Acceptance 2: `Record the decision` | 本檔全文 | 不適用產品重現；序列順序、撤回的判斷、十四條範圍與六項先決條件均已記錄 | `python3 scripts/validate_repository.py`、`python3 scripts/check_secret_hygiene.py`、`git diff --check origin/dev...HEAD`，結果記於 `handoff` | 決議尚未套用至父卡產品分支 |
| Acceptance 3: `scope cut` | 「範圍切分與後續接力」「五個新增路徑」的修改邊界 | 不適用產品重現；父卡不得改 `threads.py`、`http.py`、`booking.py`、`decisions.py`、`refunds.py`、`run_full_v1.py`，也不取得三個完整目錄 | 「可重跑的檢查」列出 `FV1-APP-SINGLE-ENTRY` 及其下游均為 `downstream` | `FV1-APP-SINGLE-ENTRY` 尚未開工 |
| Acceptance 4: `or explicit follow-up needed by the parent task` | Action 0–3 與六項先決條件；「範圍切分與後續接力」 | 不適用產品重現；後續由既有狀態操作與既有卡承接，不另開卡 | `ai_status.py:753-775`、`:1305-1356`、`:1943-2015`、`:2245-2300`；`dispatch_policy.py:127-147`（`8817d0f5`，靜態核對） | Action 1 的相依已讀回生效；Action 0、2、3 尚未執行 |
| Acceptance 5: `Produce task-scoped commit/push/PR evidence for any canonical change` | 分支 `antigravity2/fv1-onboard-auto-question-bank-20261226-unblock-planning-decision`，PR #558；只改本檔 | 不適用產品重現；在 `8ad51e15` 之上新增提交，未 rebase、amend 或強制推送 | 本機、遠端與 PR head 的 SHA 記於 `handoff` | `8ad51e15` 的 CI 不適用於新版，須取得同版 CI 才能整合 |
| Acceptance 6: `Update the parent task with the concrete unblocked next step` | `## PARENT_NEXT`、「現況核對」、Action 0 | 舊版內嵌固定的 `next` 文字，會蓋掉父卡完整盤點 → 改以父卡當下內容為準 | 看板讀回：父卡五項相依與 `next` 已含三張上游卡、五個路徑及完整盤點 | 本 worker 不能寫父卡。本卡 `resolved_parent_next` 與父卡 `next` 仍不同，待 Supervisor 執行 Action 0 |

## PARENT_NEXT

> [!IMPORTANT]
> 合併本卡時，父卡必須維持 `blocked`、`waiting_for=Codex2`。合併前先完成 Action 0；若整合流程帶入 `PARENT_STATUS`，只能是 `blocked`，且不得帶入 `PARENT_NEXT` 文字。

本節不提供固定字串。父卡 `next` 以看板當下內容為準，復工時由 Supervisor 照下列規則整理成 `PARENT_NEXT_TEXT`：

1. 以父卡當下的 `next` 為底，保留【完整盤點】的「本次一併完成」「由其他卡處理」「已完成」三段，逐項不刪減。
2. 只把開頭的「維持 blocked」與等待上游的敘述，改成六項先決條件已成立的讀回結果，附三張上游卡的合併 SHA。
3. 確認仍含下列內容，缺少才補：
   - 沿 `antigravity/fv1-onboard-auto-question-bank-20261226` 的 `bbe7b8f297d969def14f882efc96dd3f653a5593` 正常合併 `origin/dev`，保留發布歷史與 `FV1-RAG-ANSWER-QUALITY` 的判證格式。
   - 依本檔「父卡核定修復邊界」(a)–(c) 修復，遵守「範圍切分與後續接力」。
   - 一個 PR 交付完整盤點，新 SHA 重新取得完整 CI，並由異家且未參與實作的審查者獨審。
4. 全文不超過 4000 字元。
