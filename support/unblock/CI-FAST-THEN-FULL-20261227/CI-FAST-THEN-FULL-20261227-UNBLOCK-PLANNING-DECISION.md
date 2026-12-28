# CI-FAST-THEN-FULL-20261227 規劃決議：`run-name` 契約衝突與雙卡循環死鎖解卡順序

- **日期**：`2026-12-28`
- **任務**：`CI-FAST-THEN-FULL-20261227-UNBLOCK-PLANNING-DECISION`
- **原決議（`e2d8a470`）**：Owner `Antigravity`｜Reviewer `Codex2`（`Codex2` 於 `2026-12-27T23:26:59Z` 核准 `e2d8a470729fe2b6ef594742115f37b607548634`，僅適用於該版本）
- **前輪修訂（`bbcc33d0`，2026-12-29）**：Owner `Claude`｜Reviewer `Codex`，沿 [PR #590](https://github.com/ajoe734/travel-ai-platform/pull/590) 原分支續作。須區分「Supervisor 修訂底稿」與「`Claude` 提交」：Supervisor 工作樹 `~/.local/state/development-supervisor/work`（基準 `8817d0f51423e85b2d7dee305d22cb49b625bc70`）內未提交同名檔之 `git hash-object` 為 `2f9a3d33b85b4d4b7901ea7a491d6a29e2ca0b73`（依 `~/.local/state/development-supervisor/history.jsonl` `2026-12-28T02:24:01Z`／`ts: 1798424641`／invocation `96854052778a436484cdf4204915fc4c`，由 `provider=codex`、`model=gpt-6.3-astra` 直接修訂交付順序與驗收表，並見 `2026-12-28T02:29:14Z` Supervisor `note`）；而 `git rev-parse bbcc33d0:support/unblock/CI-FAST-THEN-FULL-20261227/CI-FAST-THEN-FULL-20261227-UNBLOCK-PLANNING-DECISION.md` 為 `7a16bd68ad86b32d73678ebcf2f762e98355b4e5`，逐段比對係經 `Claude` 改寫後承接，**並非**原 blob `2f9a3d33...` 原樣提交，亦不得將該底稿歸為 `Claude`（詳見 §3.7）。`Codex2` 對 `e2d8a470` 的核准不適用於修訂後版本。
- **接回修訂（`43a7eb5f`，2026-12-29）**：Owner `Antigravity`｜Reviewer `Codex`，快轉接回 `bbcc33d0d4d89d37709dd0df85f180f9c1617b24` 後正常合併 `origin/dev`（`62d8426d3dc2ac636beb1a14bedaccf10299483e`），保留 `Claude` 增量、`e2d8a470` 歷史簽核與 `52187832067/1`、`52380453490/1` 失敗歷史。
- **首輪退修補齊（`92015532`，2026-12-29）**：Owner `Antigravity` 沿原分支補齊 `Codex` 對 `43a7eb5fcad97dec8e68b31b0ad09ee24ece0195`（generation `673a2aa91af84327bc12b0f54e70e557`）的首輪退修兩項（母卡防回寫整合前處置與底稿歸屬／獨立審查資格說明）；該輪 `Codex` 因 `provider=codex` 曾直接參與未提交底稿，未作獨立核准。保留既有全部提交、`e2d8a470` 舊核准與兩次失敗歷史。
- **第二輪退修補齊（2026-12-29）**：Owner `Antigravity` 沿原分支修正 `Codex` 對 `920155324dbbe14b6f71ff20d17601830b4ad0a2`（generation `5ed2775d204c44ada77f99e557e0dd5a`，前輪 `43a7eb5fcad97dec8e68b31b0ad09ee24ece0195`）的第二輪退修阻擋項：將「Supervisor 經原生流程恢復母卡或處置 `resolved_parent_*`、`reassign` 異家未參與審查者、兩卡重讀與正反例回歸確認」對調至**獨審核准前**（§4 步驟 3），並於 §1、§3.6、§3.7、§5 補齊自動合併機制（`bin/ai_status.py:2788–2789`、`github_bus.py:4099–4108, 3381–3519`、本卡 `required_acceptance` 為空）與完整記憶體重現證據；保留既有全部提交、§3.7／§5.1 修正、`e2d8a470` 舊核准與歷史 CI 紀錄。未跨卡改寫母卡或派工器，亦未原樣重送 `Codex`。
- **核對基線 `origin/dev`**：`62d8426d3dc2ac636beb1a14bedaccf10299483e`（已合併 PR #586；原核對基線為 `7c4303f98e0927f2c5c78de315c23c4196b2bc0a`）
- **現役派工器 release**：`orchestrator-62d8426d3dc2ac636beb1a14bedaccf10299483e`（PID `3261866`，`~/.local/state/development-supervisor/runtime-release.json` 顯示 `loaded: "62d8426d3dc2ac636beb1a14bedaccf10299483e"`、`advancing: true`、`tasks.DEV-FIX-9ED733FCA047F00E.included: true`；舊版為 `orchestrator-54087340`／PID `2848141`）
- **父卡**：`CI-FAST-THEN-FULL-20261227`（Owner `Codex2`、Reviewer `Antigravity`、[PR #577](https://github.com/ajoe734/travel-ai-platform/pull/577)，head `8856ec099fb550c166287fc7579218c9baa8e925`；2026-12-29 即時核對為 `status: blocked`、`waiting_for: Codex2`、`last_update: 2026-12-27T23:09:59Z`，詳見 §3.7）
- **既有診斷紀錄**：[CI-FAST-THEN-FULL-20261227-UNBLOCK-MANUAL-UNBLOCK.md](CI-FAST-THEN-FULL-20261227-UNBLOCK-MANUAL-UNBLOCK.md)

> **本文件性質**：純規劃決議與範圍切分（Scope Cut）文件。本 worker 未修改任何產品碼、workflow、選案器或派工器，亦未跨卡改寫父卡或其他任務的機器狀態。

---

## 1. 決議摘要（Executive Summary）

### 核心發現：雙卡循環死鎖＋主幹 `dev` 紅燈

1. **契約衝突（非 workflow 設計錯誤，須由派工器修正）**
   - 保留 `.github/workflows/repository-validation.yml` 與 `.github/workflows/workbench-browser.yml` 的 `run-name:` 契約（`pr-fast <sha>`、`pr-full <sha>`、`pr-label-only <sha>`）；此契約早由 `DEV-FIX-B17E177D35897F24`（PR #563 / `5c6a52217298b286666e2f057cb30788bb0873c5`）確立。
   - 根因是現役 release `54087340`（與 `origin/dev` `7c4303f9` 程式碼完全相同）之 `tools/development-orchestrator/github_bus.py` 的 `_non_full_run`（L1096–1105）與 `_workflow_matches_spec`（L1350–1361）誤假設 GitHub REST API 會保留靜態 `run["name"] == workflow name`。
   - 實測 GitHub `/actions/runs` 在 workflow 設定 `run-name:` 後，會將 `.name` 與 `.display_title` 同時覆寫為 `run-name` 值，僅 `.path` 保留穩定的 workflow 路徑。

2. **既有派工器修正卡已合併並完成換版**
   - `DEV-FIX-9ED733FCA047F00E`（[PR #586](https://github.com/ajoe734/travel-ai-platform/pull/586)）同時承接 `tools/development-orchestrator/github_bus.py` 相容修正與 `tests/ci/test_ci_select_tests.py` 三項斷言修正。原決議核對 head 為 `eb121ea7cbfb4e90e7144ba6c989f677e37300cf`，最終合併 head 為 `bae932c221afdf9e2914bbc92300d45aaea28e74`，已於 `2026-12-28T20:46:17Z` 合併為 `62d8426d3dc2ac636beb1a14bedaccf10299483e`（看板 `status: done`，§3.5）。
   - 現役派工器 PID `3261866` 已載入 `orchestrator-62d8426d3dc2ac636beb1a14bedaccf10299483e`（`advancing: true`），實測對 PR #577 的 12 筆 live runs 可全數辨識（§3.5）。
   - 不另開與 #586 重疊的 `github_bus.py` 修正卡，亦不另拆選案修正前置卡。

3. **雙卡循環死鎖已破除**
   - 原先 #577 需先取得可辨識動態名稱的派工器，#586 則需要 `dev` 上的選案測試修正。
   - 隨 #586 合併（`62d8426d`）並由 PID `3261866` 載入，兩項前置條件均已完成；兩個 PR 不再互相等待。

### 交付決議

1. **保留 #577 的 `run-name` 契約**，辨識修正與選案測試的三項斷言修正已由 #586 合併承接（`62d8426d`）。
2. **移除已失效指示**（明列取代關係）：
   - 原 `e2d8a470`「另拆 `CI-SELECT-TESTS-DEV-FIX-20261228` 單檔前置卡」已由 #586 承接取代，不再執行。
   - 原 #589「必須先合併 #577」的循環順序已失效，不再適用。
   - 原 `bbcc33d0`「#586 尚未合併、派工器仍待換版」已完成，更新為目前既成事實（§3.5、§4）。
3. **保留 #577 的完整驗收義務**：#586 合併並換版僅解除前置死鎖，不免除 #577 自身對新候選 SHA 的驗收責任——仍須實際通過**完整檢查**（核准後單次 `ci-full` 觸發且所有必要工作 `SUCCESS`）、**舊版完整檢查取消**（`cancel-stale-full` 精確取消同 workflow／同 PR／不同 head 的 `pr-full`）與**推送／PR 去重**。
4. **母卡防回寫風險與獨審核准前必要處置**：本卡 owner 不跨卡改寫父卡狀態、相依、範圍或驗收項目，亦不修改派工器。即時重讀顯示母卡 `CI-FAST-THEN-FULL-20261227` 仍為 `status: blocked`、`waiting_for: Codex2`（`last_update: 2026-12-27T23:09:59Z`），與本卡保存之 `resolved_parent_*` 三欄逐字相同，**恰好保留了過期阻塞指示**（含 `Active 54087340`、`52183484069 remains IN_PROGRESS`）。現役 `62d8426d` 的 `bin/ai_status.py:2788–2789` 一經核准即轉入 `integrating`，`github_bus.py:4099–4108`、`3381–3519` 的自動合併已啟用（同 SHA 門檻通過後即請求合併，不會等待文件後續步驟），且本卡 `required_acceptance` 為空（合併後沒有額外處置階段）；同時 `github_bus.py:3339–3369` 的 `reconcile-candidate` 未提供 `PARENT_NEXT`／`PARENT_STATUS`／`PARENT_WAITING_FOR`，合併時將觸發 `transition_after_merge → apply_unblock_parent_resolution`（`bin/ai_status.py:753–775, 1313–1346`），將本卡變為 `done`、把舊 `blocked` 決議回寫母卡並新增 1 筆 `open` blocker（完整記憶體驗證見 §3.7）。因此 **PR #590 獨審核准前（§4 步驟 3），須先由 Supervisor 經原生流程核實兩卡並恢復母卡或更新本卡 `resolved_parent_*`、經 `reassign` 安排異家未參與且原生合格審查者，且附兩卡重讀與正反例重跑結果**。若另有真實阻塞須寫明真實條件；**若母卡已復工，不得回寫**。

## 2. 設計方案取捨（為何保留 `run-name` 並於派工器修正）

| 評估面向 | 方案 A（採納）：保留 `run-name:`，於 `github_bus.py` 修正並換版 | 方案 B（否決）：移除兩份 workflow 的 `run-name:` 以遷就現役 `54087340` |
| --- | --- | --- |
| 與既有契約一致性 | 符合 `DEV-FIX-B17E177D35897F24`（`5c6a5221`）已確立的 `pr-fast` / `pr-full` / `pr-label-only <head_sha>` 契約 | 破壞既有 run 分類契約 |
| 非完整執行隔離（`_non_full_run`） | 搭配 `path` 精確核對與 `<kind> <head_sha>` 完整比對，可正確區分快速檢查、無關標籤與完整檢查 | 移除 `run-name:` 後 GitHub 將 `display_title` 設為 commit 訊息而非 `pr-fast <sha>` / `pr-label-only <sha>`，`_non_full_run` 仍永遠回傳 `""` |
| 無關標籤誤傷風險 | 無關標籤（如 `travel-review`）觸發的 `pr-label-only` 執行不會覆蓋有效 `pr-full` | 略過執行會與 `pr-full` 共享同一 `_run_context` 與 `matching_runs`，覆蓋有效 `pr-full` 結果或於 60 秒後觸發 `_reconcile_unpassable_full_ci` 誤退修 |
| 舊版取消邏輯（`cancel-stale-full`） | 持續以 `.path` + `.display_title \| startswith("pr-full ")` 精確取消舊 head 的完整 run，不誤傷 `pr-fast` 或同 SHA 執行 | 失去辨識 `pr-full` 的標記，無法區分快速與完整執行 |
| 範圍與執行成本 | `DEV-FIX-9ED733FCA047F00E`（PR #586）已合併至 `origin/dev`（`62d8426d`）並由現役 PID `3261866` 載入，無須重寫 workflow | 無法解決上述分類缺陷且仍需改動派工器 |

---

## 3. 實測現況與唯讀證據

§3.1 為現行現役狀態（附 2026-12-28 歷史基線對照）；§3.2–§3.4 保留 2026-12-28 歷史紀錄；§3.5–§3.7 為 2026-12-29 實測更新。

以下 PR 相關 hosted 執行皆明確區分「PR 合併結果」（含 `PR head SHA` 與 `實際檢出 SHA`）與 `dev` direct push 執行，遵守 `AI_COLLABORATION_GUIDE.md` §5。

### 3.1 現役派工器與 `origin/dev` 一致性

- **現行現役（2026-12-29）**：
  - `.artifacts/releases/active` 指向 `/home/hsinping_hung_cctech_support_com/workspace/travel-ai-platform/.artifacts/releases/orchestrator-62d8426d3dc2ac636beb1a14bedaccf10299483e`。
  - `~/.local/state/development-supervisor/runtime-release.json`：`pid: 3261866`、`loaded: "62d8426d3dc2ac636beb1a14bedaccf10299483e"`、`advancing: true`、`tasks.DEV-FIX-9ED733FCA047F00E.included: true`。
  - `ps -ef | grep supervisor_runtime.py` 確認僅有單一行程 PID `3261866`。
  - `origin/dev` 為 `62d8426d3dc2ac636beb1a14bedaccf10299483e`。
- **歷史對照（2026-12-28）**：原決議核對時 `.artifacts/releases/active` 指向 `orchestrator-54087340f601480fe1e0bd5281659d4779786e4e`（PID `2848141`、`advancing: true`），且與當時 `origin/dev`（`7c4303f9`）之 `github_bus.py` 完全相同（`diff -u` 為空）。

### 3.2 現役 `54087340` `github_bus.py` 對 PR #577 即時 API 回應之唯讀探測

直接載入現役 release `54087340` 之 `github_bus.py`，呼叫 `_workflow_matches_spec` 與 `_non_full_run` 對 live `/actions/runs?head_sha=...` 測試：

| 目標 PR #577 head SHA | 查詢 run 數 | `matched_spec` | `non_full` | API 實測欄位樣本 |
| --- | --- | --- | --- | --- |
| `a0077f0ef7e720a18dd36047f820ef48e8541c3a`（含已 `success` 的 `pr-full` run `52162989493` 與 `52162989438`） | `10` | `[]` | `[]` | `.name == .display_title == "pr-full a0077f0ef7e720a18dd36047f820ef48e8541c3a"`；`.path` 為 `.github/workflows/repository-validation.yml` / `.github/workflows/workbench-browser.yml` |
| `8856ec099fb550c166287fc7579218c9baa8e925`（現行 PR #577 head；run `52183484069` `pr-fast`、`52183484056` `pr-label-only`） | `2` | `[]` | `[]` | `.name == .display_title == "pr-fast 8856ec09..."` / `"pr-label-only 8856ec09..."`；`.path` 分別為兩份 workflow 路徑 |

### 3.3 PR #577 現行候選 `8856ec099fb550c166287fc7579218c9baa8e925` 快速執行最新狀態

補齊父卡 `next` 於 `2026-12-27T23:05Z` 仍記錄為 `IN_PROGRESS` 後的終態：

- **`Repository validation` run `52183484069` attempt 2（`52183484069/2`）**（`event: "pull_request"`，**PR 合併結果**，非直接檢出 head；`PR head SHA: 8856ec099fb550c166287fc7579218c9baa8e925`；`實際檢出 SHA: 5e7bb1cdd922ace7174267b9efc30b68a84ac99d`，來源 job `161368421552` 日誌 `Show event, checked-out SHA and PR head SHA`；attempt 1 已先取消）：
  - 已於 `2026-12-27T23:06:59Z` 完成（`status: COMPLETED`、`conclusion: SUCCESS`，`name`/`displayTitle: "pr-fast 8856ec099fb550c166287fc7579218c9baa8e925"`）。
  - Jobs：`cancel-stale-full` `SUCCESS`、`validate-fast` `SUCCESS`、`db-migration-lifecycle` `SKIPPED`、`db-repository-tests` `SKIPPED`。
- **`Workbench browser` run `52183484056`**（`event: "pull_request"`，**PR 合併結果**；`PR head SHA: 8856ec099fb550c166287fc7579218c9baa8e925`；`cancel-stale-full` job `161366207261` 未執行 checkout 故無實際檢出 SHA）：
  - 已於 `2026-12-27T22:48:33Z` 完成（`status: COMPLETED`、`conclusion: SUCCESS`）。
  - Jobs：`cancel-stale-full` `SUCCESS`、`workbench-browser` `SKIPPED`、`workbench-api-browser` `SKIPPED`。
- **判定警示**：上述僅代表 `8856ec09` 的快速檢查與 `cancel-stale-full` 已結束，**絕不**代表完整檢查通過或可交審合併。

### 3.4 PR #586 舊 head `eb121ea7cbfb4e90e7144ba6c989f677e37300cf` 核對（已由 §3.5 更新）

- **已含 `run-name` 相容修正**：唯讀檢視 PR #586 的 `tools/development-orchestrator/github_bus.py` 補丁：
  - `_non_full_run`（L1096–1124，補丁 hunk L1098 起）：已接受 `run["name"] == f"{kind} {head_sha}"`（配合設定 `path` 核對），同時保留舊版靜態 `name` + `display_title` 格式。
  - `_workflow_matches_spec`（L1409–1433，動態 `run-name` 分支 L1418–1433）：在 `expected_path` 命中前提下，除靜態 `expected_name` 外亦接受 `event == "pull_request"` 的 `pr-full / pr-fast / pr-label-only <head_sha>`。
- **失敗原因為 `dev` 基線紅燈**：
  - [run 52171938542](https://github.com/ajoe734/travel-ai-platform/actions/runs/52171938542)（`event: "pull_request"`，**PR 合併結果**；`PR head SHA: eb121ea7cbfb4e90e7144ba6c989f677e37300cf`；`實際檢出 SHA: de4de0102927c06ac48350549bb4ade6ec076beb`，來源 job `161328869595` 日誌，引自 PR #589 查證紀錄）與 `dev` direct-push [run 52115917462](https://github.com/ajoe734/travel-ai-platform/actions/runs/52115917462)（直接檢出 `7c4303f98e0927f2c5c78de315c23c4196b2bc0a`）皆因 `tests/ci/test_ci_select_tests.py::test_selection_on_the_current_repository` 3 項斷言失敗。
  - 根因：`f1ac4169`（PR #572）變更 `services/application/__main__.py:197` 使 `tests/voice_evidence_test.py` 被保守選入；而 PR #546（`7c4303f9`）沿用舊綠燈基線合併。該 head 僅改動 `tools/development-orchestrator/github_bus.py` 與 `tools/development-orchestrator/test_github_bus.py`。

### 3.5 PR #586 已合併並由 PID `3261866` 載入 `62d8426d`

- **看板與合併狀態**：`DEV-FIX-9ED733FCA047F00E` 為 `status: done`（Owner `Codex`、Reviewer `Claude`、`reviewed_sha: bae932c221afdf9e2914bbc92300d45aaea28e74`）。[PR #586](https://github.com/ajoe734/travel-ai-platform/pull/586) 已於 `2026-12-28T20:46:17Z` 合併為 `merge_sha: 62d8426d3dc2ac636beb1a14bedaccf10299483e`，並已由現役派工器 PID `3261866` 載入（`orchestrator-62d8426d3dc2ac636beb1a14bedaccf10299483e`，`advancing: true`）。
- **PR #586 完整 CI（合併前收證）**：[run 52372944278](https://github.com/ajoe734/travel-ai-platform/actions/runs/52372944278) attempt 1 為 PR 合併結果，實際檢出 SHA `2d57ea25c6a7a75021f70521ce8ca70327131b42`，PR head SHA `bae932c2`。`validate`（8623 passed）、`db-migration-lifecycle`、`db-repository-tests` 皆 `SUCCESS`。
- **`dev` direct-push 完整 CI（合併後收證）**：[run 52382220783](https://github.com/ajoe734/travel-ai-platform/actions/runs/52382220783) attempt 1（`event: push`，直接檢出 `62d8426d3dc2ac636beb1a14bedaccf10299483e`，`2026-12-28T20:46:20Z`–`21:04:32Z`）：`validate`（job `162025364788`，`8623 passed, 1449 warnings`）、`db-migration-lifecycle`（job `162025365215`）、`db-repository-tests`（job `162025365347`）皆 `SUCCESS`。
- **選案測試**：`62d8426d` 已包含 `tests/ci/test_ci_select_tests.py` 三項斷言修正（與 #577 的 `8856ec09` 逐字相同）。本卡合併 `origin/dev`（`62d8426d`）後於本機重跑 `test_selection_on_the_current_repository` 六例：`6 passed, 632 deselected in 104.83s`（exit `0`，詳見 §5）。
- **現役 `62d8426d` 辨識實測（唯讀 probe）**：載入現役 `/home/hsinping_hung_cctech_support_com/workspace/travel-ai-platform/.artifacts/releases/orchestrator-62d8426d3dc2ac636beb1a14bedaccf10299483e/tools/development-orchestrator/github_bus.py`，對 PR #577 兩組 live runs 呼叫 `_workflow_matches_spec` 與 `_non_full_run`：

| #577 head | run 數 | 歷史 `54087340` | 現役 `62d8426d`（PID `3261866`） |
| --- | --- | --- | --- |
| `a0077f0e` | 10 | 0 | 10（`pr-full` 4、`pr-fast` 1、`pr-label-only` 5） |
| `8856ec09` | 2 | 0 | 2（`pr-fast` 1、`pr-label-only` 1） |

  負向樣本實測（取 `id=52162989438`、`path=".github/workflows/workbench-browser.yml"`）：原始樣本 `_workflow_matches_spec` 回傳 `True`；竄改 `path`（`.github/workflows/wrong.yml`）、竄改 `name`/`display_title` 中的 SHA（全 `0`）或竄改前綴（`pr-other <sha>`）後，`_workflow_matches_spec` 皆回傳 `False`。
- **合併試算**：#586 併入 `dev` 後，`git merge-tree`（`bbcc33d0` 與 `origin/dev` `62d8426d`）無衝突（本卡合併結果僅變更本決議文件）；#577 併入 #586 後，選案測試不再有差異，只剩兩份 workflow、`tests/ci/test_ci_fast_then_full_workflows.py` 與 `AI_COLLABORATION_GUIDE.md`。

### 3.6 PR #590 舊 head `e2d8a470` 與 `bbcc33d0` 失敗歷史

1. **`e2d8a470`（`52187832067/1`，保留歷史簽核與失敗紀錄）**：
   - `Codex2` 於 `2026-12-27T23:26:59Z` 核准 `e2d8a470729fe2b6ef594742115f37b607548634`（僅適用於該版本，不適用於後續修訂）。
   - [run 52187832067](https://github.com/ajoe734/travel-ai-platform/actions/runs/52187832067) attempt 1 為 PR 合併結果，實際檢出 SHA `7dc60fb58b1aca71db5f22ffecd717a076b0666b`。兩個 DB 工作通過，`validate`（job `161380273928`）為 3 failed、8620 passed。
   - **首個失敗**：`test_selection_on_the_current_repository` 的 `services/billing/export.py` 案例，`tests/ci/test_ci_select_tests.py:1624` 的 `assert not any(path.startswith(excluded) for path in selected)` 得到 `assert not True`（被排除的 `tests/voice_evidence_test.py` 實際被選入）。另外兩例為 `tools/development-orchestrator/common.py` 與 `AGENTS.md`，斷言與原因相同。
   - **本機重現**：在 `7c4303f9` 只跑這六例，結果為 3 failed、3 passed，失敗案例相同。
2. **`bbcc33d0`（`52380453490/1`，#586 合併前觸發之失敗歷史）**：
   - [run 52380453490](https://github.com/ajoe734/travel-ai-platform/actions/runs/52380453490) attempt 1（`2026-12-28T20:35:50Z`–`20:52:28Z`，早於 #586 合併時間 `20:46:17Z`）為 `event: pull_request` **PR 合併結果**，`PR head SHA: bbcc33d0d4d89d37709dd0df85f180f9c1617b24`，`實際檢出 SHA: 9a31a5930024fd833248f85794d2914e37190cf8`（`Merge bbcc33d0... into 7c4303f9...`）。
   - Jobs：`db-migration-lifecycle`（job `162019326299`）`SUCCESS`、`db-repository-tests`（job `162019326350`）`SUCCESS`、`validate`（job `162019325613`）`FAILURE`（`3 failed, 8620 passed, 1449 warnings`，失敗同為上述三例）。
3. **`43a7eb5f`（PR #590 首輪退修紀錄，generation `673a2aa91af84327bc12b0f54e70e557`）**：
   - `Codex` 於首輪審查退修 `43a7eb5fcad97dec8e68b31b0ad09ee24ece0195`，列明兩項缺失：(1) 母卡三欄相同恰好保留失效阻塞，未覆寫環境時合併會回寫舊 `next` 並新增 `open` blocker；(2) 底稿 `2f9a3d33...` 實為 Supervisor 工作樹中 `provider=codex` 修訂底稿，`bbcc33d0`（`7a16bd68...`）係經 `Claude` 改寫承接，且原生獨立性檢查未涵蓋該未提交底稿，故 `Codex` 不作獨立核准。
   - 同版 hosted `Repository validation` run `52392335659/1` 在退修當下仍為 `in_progress`，未據此退修，亦不計為通過。
4. **`92015532`（PR #590 第二輪退修紀錄，generation `5ed2775d204c44ada77f99e557e0dd5a`）**：
   - `Codex` 確認 §3.7 與 §5.1 已補齊回寫機制、底稿歸屬與獨審限制，但就相同連續兩輪缺陷（`43a7eb5f → 92015532`）退修：§4 L156–158 將獨審與完整 CI（步驟 3）排在母卡處置（步驟 4）之前，L164、172、182 仍列待處置；而現役 `62d8426d` `bin/ai_status.py:2788–2789` 一核准即進入 `integrating`，`github_bus.py:4099–4108, 3381–3519` 已啟用自動合併，且本卡 `required_acceptance` 為空，無法保證先處置再整合。
   - 即時兩卡未變，完整記憶體重現（`transition_after_merge → apply_unblock_parent_resolution`，未覆寫 `PARENT_*`）仍使 helper 變為 `done`、母卡被回寫 `Active 54087340`／`52183484069 remains IN_PROGRESS` 並新增 1 筆 `open` blocker；`Codex` 未核准並要求 Supervisor 經 `reassign` 換為未參與底稿且原生合格的異家審查者，勿原樣重送 `Codex`。
   - 同版 hosted `Repository validation` run `52394988553/1` 在審查查驗時仍為 `in_progress`，未計通過，亦非退修原因。
5. **結論**：前兩次 CI 失敗皆源自合併當時 `dev` 基線 `7c4303f9` 未含 #586。本分支已於 `2611823b` 正常合併 `origin/dev`（`62d8426d`），不改寫或覆蓋 `e2d8a470` 舊核准與上述兩次失敗歷史。本輪僅修正本決議文件 §1、§3.6、§3.7、§4、§5 之順序與證據並推送新 SHA，因 §4 步驟 3 尚待 Supervisor 處置母卡與 `reassign` 異家審查者，本輪以 `progress` 維持 `in_progress`、**不**呼叫 `handoff` 送審 `Codex`。

### 3.7 底稿歸屬、獨審資格與母卡即時狀態／回寫驗證（2026-12-29）

- **底稿歸屬與提交差異核實（區分 Supervisor 底稿與 `Claude` 提交）**：
  - 本任務 worktree 乾淨、無未提交修改；本輪修正前 `origin/antigravity/ci-fast-then-full-20261227-unblock-planning-decision` 與 PR #590 head 均為 `920155324dbbe14b6f71ff20d17601830b4ad0a2`（前輪為 `43a7eb5fcad97dec8e68b31b0ad09ee24ece0195`）。
  - **Supervisor 修訂底稿（未提交）**：位於 `~/.local/state/development-supervisor/work/support/unblock/CI-FAST-THEN-FULL-20261227/CI-FAST-THEN-FULL-20261227-UNBLOCK-PLANNING-DECISION.md`（該工作樹 HEAD `8817d0f51423e85b2d7dee305d22cb49b625bc70`），`git hash-object` 為 `2f9a3d33b85b4d4b7901ea7a491d6a29e2ca0b73`。
  - **底稿編修參與紀錄**：`~/.local/state/development-supervisor/history.jsonl`（L2632，`2026-12-28T02:24:01Z`，`ts: 1798424641`，invocation `96854052778a436484cdf4204915fc4c`）記錄 `provider: "codex"`、`model: "gpt-6.3-astra"` 直接修訂本決議的交付順序與驗收表（`actions.CI-FAST-THEN-FULL-20261227-UNBLOCK-PLANNING-DECISION.reason`）；另見 `ai-activity-log.jsonl`（L20120，`2026-12-28T02:29:14Z`）之 Supervisor `note`（要求自專用工作區取回草稿、核對參與紀錄並由未參與者異家獨審）。
  - **`Claude` 提交（`bbcc33d0`）**：`git rev-parse bbcc33d0:support/unblock/CI-FAST-THEN-FULL-20261227/CI-FAST-THEN-FULL-20261227-UNBLOCK-PLANNING-DECISION.md` 為 `7a16bd68ad86b32d73678ebcf2f762e98355b4e5`。逐段 `diff -u` 比對底稿與 `bbcc33d0` 可確認係經 `Claude` 改寫後承接，**並非**原 blob `2f9a3d33...` 原樣提交，亦不得將該底稿歸為 `Claude`。
  - **原生獨立審查資格限制**：對已交審候選執行現役 `ai_status.reviewer_eligible` 與 `control_plane/infra/review_source.py` `_source_independent` 時，`Codex` 會因 Git 範圍（`refs/remotes/origin/dev..<sha>`）未涵蓋上述未提交底稿而為 `True`（註：本輪退修回 `in_progress` 後尚未重掛 `candidate_review_handoff`，實測 `reviewer_eligible=True`、`_source_independent=None`；交審重掛時原生只掃 Git commit 範圍，仍看不到該未提交底稿）。因此 `Codex` **不作獨立核准**；須由 Supervisor 核對底稿參與紀錄，並安排**未參與底稿且符合原生資格的異家審查者**。
- **母卡即時狀態重讀與記憶體回寫驗證**（使用現役 `orchestrator-62d8426d` 之 `ai-status.sh show` 與 `bin/ai_status.py`）：
  - `CI-FAST-THEN-FULL-20261227`：`status: "blocked"`、`waiting_for: "Codex2"`、`last_update: "2026-12-27T23:09:59Z"`，`next` 仍含 `Active 54087340` 與 `52183484069 remains IN_PROGRESS`。
  - 本卡保存之 `resolved_parent_status`（`"blocked"`）、`resolved_parent_waiting_for`（`"Codex2"`）、`resolved_parent_next` 與母卡目前三欄逐字相等，**恰好保留了失效的阻塞指示**（本卡未改寫父卡）。
  - **本卡 `required_acceptance` 與自動合併／交審限制核對**：
    - `required_acceptance(helper)` 實測為 `[]`（空陣列，合併後沒有額外處置階段）。
    - `bin/ai_status.py:2788–2789`：`approve` 一旦成功即進入 `integrating`（`candidate_required(task)` 為真時）；`github_bus.py:4099–4108`、`3381–3519` 已啟用自動合併，同 SHA 完整門檻通過後即請求合併，不會等待文件後續步驟。
    - `github_bus.py:3339–3369`：`reconcile-candidate` 未傳 `PARENT_NEXT`／`PARENT_STATUS`／`PARENT_WAITING_FOR`。
    - `bin/ai_status.py:2179–2180`：`reassign` 僅 Supervisor 可執行，且換 `reviewer` 要求狀態位於 `backlog`/`todo`/`in_progress`/`review`；`bin/ai_status.py:2606–2609`：`handoff` 拒絕送給現任 `reviewer` 以外的對象。因此本輪維持 `in_progress` 並以 `progress` 回報，不呼叫 `handoff` 重送 `Codex`。
  - **完整記憶體驗證（`tasks=[helper, parent]` 副本、`blockers=[]`、`handoffs=[]`、未覆寫 `PARENT_*`、僅攔截 `append_log` 外部寫入）**：呼叫現役 `bin/ai_status.py:1260–1296` `unblock_parent_resolution_fields` 與 `:753–775` `transition_after_merge → :1313–1346` `apply_unblock_parent_resolution`：
    - **正向例（現役 `blocked` 母卡）**：`unblock_parent_resolution_fields` 回傳 `resume_status="blocked"`、`parent_waiting_for="Codex2"` 與含 `Active 54087340`、`52183484069 remains IN_PROGRESS` 的舊 `parent_message`；執行 `transition_after_merge` 後 helper 變 `done`、母卡仍為 `blocked`/`Codex2` 且 `next` 含兩段過期阻塞字串，`blockers` 新增 `1` 筆 `status: "open"`（exit `0`）。
    - **對照組（模擬 `in_progress` 母卡，移除 `waiting_for`）**：`unblock_parent_resolution_fields` 回傳 `None`；執行 `transition_after_merge` 後 helper 變 `done`、母卡維持 `in_progress` 且 `next` 不變，`blockers` 新增 `0` 筆（exit `0`）。
  - **獨審核准前必備處置（§4 步驟 3）**：PR #590 獨審核准前，須先由 Supervisor 經原生流程核實兩卡並恢復母卡或更新本卡 `resolved_parent_*`、經 `reassign` 安排異家未參與且原生合格審查者，並重讀兩卡與重跑上述正反例確認不再寫回舊指示或覆蓋已復工母卡。若仍有其他真實阻塞則寫明真實條件；**若母卡已復工，不得回寫**。

## 4. 交付與接回順序

| 步驟 | 狀態 | 執行者 | 動作 | 完成條件／證據 |
| --- | --- | --- | --- | --- |
| 1 | **已完成** | #586 Reviewer 與派工器 | 對 `bae932c2` 獨立審查並合併（含選案三項斷言修正） | 已合併為 `62d8426d3dc2ac636beb1a14bedaccf10299483e`（`2026-12-28T20:46:17Z`）；`dev` push run `52382220783/1` 全 `SUCCESS` |
| 2 | **已完成** | Supervisor | 依原生流程換版現役派工器 | `runtime-release.json` `loaded: "62d8426d..."`、單一行程 PID `3261866`、`advancing: true`、`DEV-FIX-9ED733FCA047F00E.included: true` |
| 3 | **待獨審核准前執行（必備關卡；目前待 Supervisor 處置）** | `Supervisor` → `Antigravity` | (1) Supervisor 核對本定位與分工，以 `#586` 已載入 `62d8426d`、`52183484069/2` 快速成功的新證據，經原生流程恢復母卡 `CI-FAST-THEN-FULL-20261227` 或處理本卡 `resolved_parent_*`（有其他真實阻塞才保留並寫明原因；**已復工不得回寫**）；(2) Supervisor 核對 `provider=codex` 底稿 `2f9a3d33...` 參與紀錄，經原生 `reassign` 安排未參與底稿且符合原生資格的異家審查者（勿原樣重送 `Codex`）；(3) 處置完成後重讀兩卡（`ai-status.sh show`）並重跑 §3.7 記憶體正反例（`unblock_parent_resolution_fields` 與 `transition_after_merge → apply_unblock_parent_resolution`），確認不再寫回舊指示或覆蓋已復工母卡，記錄證據後再由 `Antigravity` `handoff` 給新審查者 | 兩卡重讀與正反例重跑通過（無過期阻塞回寫、已復工母卡不變且 0 新阻塞）；本卡 `reviewer` 已 `reassign` 為未參與底稿且符合原生資格的異家審查者 |
| 4 | **待步驟 3 完成後執行** | Supervisor `reassign` 指定之異家審查者與派工器（`github_bus.py`） | 對通過步驟 3 驗證並推送之 PR #590 新候選 SHA 獨立審查並核准；核准後（`bin/ai_status.py:2788–2789` 即進 `integrating`）由派工器觸發同 SHA 完整 CI（`ci-full`），所有必要工作 `SUCCESS` 後由自動合併（`github_bus.py:4099–4108, 3381–3519`）整合至 `dev` | 同 SHA 異家未參與審查者核准、同 SHA 完整 CI 全 `SUCCESS` 且自動合併落地；因步驟 3 已前置完成，合併後不會回寫過期阻塞 |
| 5 | **前置已滿足，待母卡復工** | #577 Owner（`Codex2`）與 Reviewer（`Antigravity`） | `#586` 已載入 `62d8426d`、`52183484069/2` 快速成功；`Codex2` 在 `codex2/ci-fast-then-full-20261227` 正常同步 `origin/dev`、去除已接回的 `tests/ci/test_ci_select_tests.py` 重複選案差異（縮減為四檔）、更新證據並以新 SHA 重交 `#577` | 新 SHA 必須保留並實證：**舊版完整檢查取消（`cancel-stale-full`）**、**同版推送／PR 去重**及**完整檢查合併門檻** |

- 步驟 1、2 均已完成；不再有「仍待換版」、「另拆選案修正前置卡」或「必須先合併 #577」的前置條件。
- 已推送的分支一律用一般合併與推送，不 rebase 或 force push。
- **所有權邊界**：本卡 owner（`Antigravity`）不跨卡改寫母卡狀態，亦不修改 `github_bus.py`／`ai_status.py` 等派工器程式。
- **底稿參與與獨立審查**：Supervisor 須核對底稿 `2f9a3d33b85b4d4b7901ea7a491d6a29e2ca0b73` 之參與紀錄（`history.jsonl` `2026-12-28T02:24:01Z`、`invocation 96854052778a436484cdf4204915fc4c`、`provider=codex`、`02:29:14Z` Supervisor `note`），經 `reassign` 安排未參與底稿且符合原生資格的異家審查者獨立審查並首輪列全問題；`Codex` 此次不作獨立核准。
- **獨審核准前母卡處置與換審（步驟 3）**：因 `bin/ai_status.py:2788–2789` 一核准即 `integrating`、`github_bus.py:4099–4108, 3381–3519` 自動合併已啟用且本卡 `required_acceptance` 為空，母卡處置與兩卡重讀＋正反例重跑**必須**排在步驟 4 獨審核准前；步驟 3 尚未完成前，`Antigravity` 維持 `in_progress` 並以 `progress` 回報（不呼叫 `handoff` 重送 `Codex`）。

## 5. 驗收與證據對照表

### 5.1 PR #590 首輪退修（`43a7eb5f`）逐項修復與驗證

| Finding／觸發情境 | 原始碼依據與修改位置 | 舊版（`43a7eb5f`）→ 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與限制 |
| --- | --- | --- | --- | --- |
| Finding 1：母卡下一步仍會寫回失效阻塞（原 L43、135–138、147、152、161） | 現役 `orchestrator-62d8426d` `bin/ai_status.py:753–775`（`transition_after_merge`）、`L1260–1296`（`unblock_parent_resolution_fields`）、`L1313–1346`（`apply_unblock_parent_resolution`）及 `github_bus.py:3339–3369`；修改本檔 §1 第 4 點、§3.3、§3.7、§4 步驟 3–5、§5 | 原文僅寫防回寫原則，漏記三欄相等恰好保留失效指示及未覆寫環境時合併會新增 `open` blocker → `92015532` 已補齊回寫機制與記憶體實測；其 §4 順序瑕疵於第二輪退修（§5.2）對調至獨審核准前 | 現役 `ai-status.sh show` 兩卡核對：`CI-FAST-THEN-FULL-20261227` 仍為 `blocked`/`Codex2`（`2026-12-27T23:09:59Z`），三欄逐字相等；記憶體呼叫 `unblock_parent_resolution_fields` 與 `transition_after_merge → apply_unblock_parent_resolution`（未覆寫 `PARENT_*`）正向例變 `done`、回寫舊指示並新增 `1` 筆 `open` blocker，對照組 `in_progress` 回傳 `None`、`0` 新阻塞（exit `0`） | Supervisor 獨審核准前處置與重讀／重跑結果見 §5.2；本卡不跨卡改狀態 |
| Finding 2：底稿歸屬與獨立審查資格（原 L6、134、151） | `~/.local/state/development-supervisor/work/...`（HEAD `8817d0f5`）、`bbcc33d0`、`~/.local/state/development-supervisor/history.jsonl`（L2632）、`ai-activity-log.jsonl`（L20120）、`control_plane/infra/review_source.py`（`_source_independent`）、`bin/ai_status.py:1936`（`reviewer_eligible`）；修改本檔標頭、§3.6、§3.7、§4 步驟 3、§5 | 原文誤寫「`Claude` 底稿（blob `2f9a3d33...`）已於 `bbcc33d0` 提交」並仍指名 `Codex` 獨審 → 本版明確區分 Supervisor 未提交修訂底稿（`2f9a3d33...`，`provider=codex`）與 `Claude` 改寫提交（`bbcc33d0` / `7a16bd68...`），並載明原生獨立檢查未涵蓋未提交底稿、`Codex` 不作獨立核准、須由 Supervisor 核對參與並經 `reassign` 安排未參與底稿且符合原生資格的異家審查者 | `git hash-object`（Supervisor 工作樹）=`2f9a3d33b85b4d4b7901ea7a491d6a29e2ca0b73`；`git rev-parse bbcc33d0:...`=`7a16bd68ad86b32d73678ebcf2f762e98355b4e5`；逐段 `diff -u` 確認改寫承接；`history.jsonl` `2026-12-28T02:24:01Z`／`96854052778a436484cdf4204915fc4c`；`02:29:14Z` Supervisor `note`（exit `0`） | 須由 Supervisor 經 `reassign` 指定未參與底稿且符合原生資格的異家審查者 |

### 5.2 PR #590 第二輪退修（`92015532`）逐項修復與驗證

| Finding／觸發情境 | 原始碼依據與修改位置 | 舊版（`92015532`）→ 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與限制 |
| --- | --- | --- | --- | --- |
| 阻擋項（`43a7eb5f → 92015532` 連續兩輪）：§4 步驟順序仍可能因自動合併寫回過期母卡阻塞 | 現役 `orchestrator-62d8426d` `bin/ai_status.py:753–775, 1260–1296, 1313–1346, 2788–2789`、`github_bus.py:3339–3369, 3381–3519, 4099–4108`、本卡 `required_acceptance` 為空（`[]`）；修改本檔 §1 第 4 點、§3.6、§3.7、§4（步驟 3／4 對調）、§5 | `92015532` §4 步驟 3 先獨審與完整 CI、步驟 4 才處理母卡，且 `approve` 一核准即 `integrating` 並自動合併 → 本版將 Supervisor 母卡處置、`reassign` 換審與兩卡重讀／正反例重跑對調至**獨審核准前**（§4 步驟 3），並於 §3.7 記錄完整 `transition_after_merge → apply_unblock_parent_resolution` 記憶體正反例實測 | 現役 `ai-status.sh show` 兩卡 + 記憶體 probe（僅攔截 `append_log`、未覆寫 `PARENT_*`，exit `0`）：正向例 helper `done`、母卡仍 `blocked`/`Codex2` 且含 `Active 54087340`／`52183484069 remains IN_PROGRESS`、新增 `1` 筆 `open` blocker；對照組 `in_progress` 回傳 `None`、母卡不變、`0` 新阻塞；`required_acceptance(helper)=[]`；本機 `validate_repository.py`、`check_secret_hygiene.py`、`eng09_preflight.py`、`git diff --check`、`eng09_scripts_test.py`（`5 passed`）、`test_selection_on_the_current_repository`（`6 passed`）全 exit `0` | Supervisor 尚未執行步驟 3（`resume-blocked` 或更新 `resolved_parent_*`）；處置後的兩卡重讀與正反例消除驗證須待 Supervisor 執行後於步驟 4 `handoff`／核准前補記 |
| 獨審換人與交審前置限制（勿原樣重送 `Codex`） | `history.jsonl` L2632（`96854052778a436484cdf4204915fc4c`、`provider=codex`）、`02:29:14Z` Supervisor `note`、`2f9a3d33...`、`bbcc33d0`（`7a16bd68...`）、`bin/ai_status.py:2179–2180, 2606–2609`；修改標頭、§3.6、§3.7、§4 步驟 3、§5 | 原 `reviewer` 仍為 `Codex`，`handoff` 會被 CLI 限制僅能送現任 `reviewer`（不可改送他人且不可原樣重送 `Codex`） → 本輪僅推送文件修訂並以 `progress` 維持 `in_progress`，保留 Supervisor `reassign` 資格，等待換審與母卡處置後再 `handoff` | 現役 `ai-status.sh show` 確認 `status: "in_progress"`、`reviewer: "Codex"`；核對 `bin/ai_status.py:2179–2180`（`in_progress` 可 `reassign`）、`:2606–2609`（`handoff` 綁定現任 `reviewer`） | 待 Supervisor 經 `reassign` 指定未參與底稿且原生合格的異家審查者 |

### 5.3 原任務驗收項（`required_acceptance`）對照

| 驗收項 | 依據 | 舊版 → 修正版結果 | 命令與證據 | 未驗項與限制 |
| --- | --- | --- | --- | --- |
| Resolve or route the missing product/contract decision through canonical planning artifacts | §1、§2；現役 `62d8426d` `github_bus.py` 的 `_non_full_run`（L1107）、`_workflow_matches_spec`（L1414） | #577 的 12 筆 live runs：歷史 `54087340` 辨識 0 筆 → 現役 `62d8426d`（PID `3261866`）辨識 12/12 筆；篡改 path/SHA/kind 負向樣本全為 `False` | §3.5 唯讀 probe（exit `0`）；PR #586 已於 `2026-12-28T20:46:17Z` 合併為 `62d8426d`、`dev` push run `52382220783/1` 全 `SUCCESS` | #577 自身新 SHA 的實際完整檢查、取消（`cancel-stale-full`）與去重仍須於 §4 步驟 5 實證 |
| Record the decision, scope cut, or explicit follow-up needed by the parent task | §1 交付決議、§4（已移除仍待換版、另拆前置卡及先合併 #577 失效指示；保留 #577 三項驗收義務；將母卡處置與換審對調至獨審核准前） | 選案六例：`7c4303f9` 3 failed、3 passed → 合併 `62d8426d` 後本機重跑 `6 passed` | `python3 -m pytest tests/ci/test_ci_select_tests.py -k test_selection_on_the_current_repository -v`（exit `0`）；保留歷史失敗 run `52187832067/1`（`e2d8a470`）、`52380453490/1`（`bbcc33d0`，PR 合併結果、檢出 `9a31a593...`）、`43a7eb5f` 首輪退修（`52392335659/1` 未計通過）及 `92015532` 第二輪退修（`52394988553/1` 查驗時進行中，未計通過） | 不免除 #577 自身完整驗收 |
| Produce task-scoped commit/push/PR evidence for any canonical change | 僅更新本檔，PR #590（沿原分支接回 `bbcc33d0`、合併 `origin/dev` `62d8426d`，保留全部提交歷史） | 純文件修訂，不適用產品碼重現；`e2d8a470` 歷史簽核僅適用原版；`43a7eb5f`、`92015532` 已退修 | 本輪全數 exit `0`：選案六例（`6 passed`）、`eng09_preflight.py --env-file .env.example --example`、`check_secret_hygiene.py`、`tests/eng09_scripts_test.py`（`5 passed`）、`validate_repository.py`、`git diff --check`；新提交 SHA 與 PR #590 head 見看板紀錄 | 維持 `in_progress` 以 `progress` 回報，待 Supervisor 完成 §4 步驟 3（母卡處置＋`reassign`）後再 `handoff` 並收錄新 SHA 之 hosted 完整 CI |
| Update the parent task with the concrete unblocked next step | §3.7、§4 步驟 3、§5.2；看板 `resolved_parent_*`；`bin/ai_status.py:753–775, 1260–1296, 1313–1346, 2788–2789`、`github_bus.py:3339–3369, 3381–3519, 4099–4108` | 不適用（遵守單卡寫入邊界，owner 不直接改寫父卡或派工器） | 2026-12-29 重讀母卡仍為 `blocked`/`Codex2`（`2026-12-27T23:09:59Z`），三欄相等保留過期指示；完整記憶體驗證 `transition_after_merge → apply_unblock_parent_resolution` 正向例回寫舊指示並新增 `1` 筆 `open` blocker，對照組 `in_progress` 回傳 `None` 且 `0` 新阻塞 | **獨審核准前（步驟 3）**須由 Supervisor 經原生流程恢復母卡或處理本卡 `resolved_parent_*` 並附重讀與正反例重跑結果；仍有其他阻塞寫明真實條件，已復工不得回寫 |
