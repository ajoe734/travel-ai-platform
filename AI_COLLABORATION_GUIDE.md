# AI Collaboration Guide

Status: canonical collaboration rules for 旅行平台 Travel AI Platform (`travel-ai-platform`) under the
development orchestrator in `tools/development-orchestrator/` (supervisor + auto workers + dashboard,
installed from drts-fleet-platform). Product rules live in `AGENTS.md` and the documents below; this
file only defines how lanes coordinate.

## 0. Repository Scope

You are in the `travel-ai-platform` repo. `AGENTS.md` is the binding engineering instruction and wins
over this guide on product, scope and external-boundary questions.

Trunk: task branches open PRs to `dev`; `main` is promoted from `dev`
by a human. See `docs/ops/branch-strategy.md`.

**其他專案的主機：** 你可能可以登入其他專案的主機。`ssh` 過去之前，先讀 `AGENTS.md` 的「其他專案的主機」：只能讀取，要改動就到對方的看板開卡。

## 0.5 Machine Truth Discipline

The dashboard and supervisor are only allowed to speak from machine truth.

Hard rules:

- if the repo has official remaining work, that work must exist in `ai-status.json` before anyone claims the project is incomplete
- if the repo has official accepted backlog, that backlog may be summarized into `current-work.md` and `docs-site/current-work.md` through the normal sync flow
- if a discussion round creates or confirms new official backlog, the supervisor must record those tasks in `ai-status.json` before returning to execution or reporting status to a human
- no lane may keep authoritative backlog only in chat, memory, or ad hoc notes
- if verbal status and control-plane status diverge, fix `ai-status.json` first, then continue discussion or execution
- `docs-site/*` is a read-only mirror; update the machine truth and let sync regenerate the mirror
- runtime inboxes, local logs, PID files, and ephemeral queue artifacts are not commit evidence and must not be treated as durable delivery output

This means:

- `done` in the dashboard means only the currently recorded backlog is done
- if more work is known to be required, it must be added to the task board immediately instead of explained only in prose

## 0.6 Delivery Compliance Gate For All Sessions

These rules apply in supervisor-managed execution, direct Codex/Claude/etc chat sessions, and any ad hoc repo work. They are not limited to supervisor wakeups.

- If you touch a fragile surface from `docs/ops/branch-strategy.md` §11.1, or make a multi-file design-intent change, do not leave the work only in the working tree at end of turn.
- Before yielding, switching tasks, or describing the work as complete, create a task-scoped anchor commit or closeout commit, whichever matches the current lifecycle state.
- Existing unrelated dirty files are not a valid reason to skip the commit. Stage only task-owned files, or move the task to a clean branch/worktree and continue.
- If a safe task-scoped commit or normal non-force push is not possible, explicitly record and report a blocker/progress state. Do not describe the work as complete.

## 0.7 交付品質與退修規範

本節是 owner、reviewer 與 Supervisor 共用的交付品質規範，適用於既有
`task_spec_ref`、`write_scopes`、`required_acceptance` 及
[candidate lifecycle](tools/development-orchestrator/skills/candidate-lifecycle.md)。
依任務板保留角色分工；指定 agy 實作、Codex 審查的任務，仍由原 owner 實修，
reviewer 唯讀核對候選。這些要求是既有流程的工作規則，不新增狀態、排程或平行驗收清單。

### 修改前：核對實際依據

- 讀本次候選的最新完整退修、正式設計與相關原始碼。逐項記下檔案與 symbol：
  實際呼叫端、元件 props／可編輯能力、API 型別及允許值、migration／資料型別、
  身分與資料歸屬的權威來源。檔名或舊摘要不能代替讀碼。
- 沿用現有實作；修改共用 constructor、契約或授權函式時，搜尋所有受影響的
  callers、替代入口與測試。需要額外檔案時，由 Supervisor 核對平行任務衝突並
  更新原 task 的 `write_scopes`；既有授權內的協調不轉成人工許可等待。

### 實作中：同一任務逐項修復

- 在原 task brief／驗收文件內，以缺陷觸發情境識別各項 finding，保留相鄰候選的
  SHA 與審查來源。依相依關係，一次完成一個可獨立驗證的修復單元；緊密相依的
  修改可成組處理。每項完成窄範圍檢查後再進下一項，最後跑受影響的整體回歸。
- 小單元是實作順序，不另開一套任務或每修一項就交審。保留全部未解 finding，
  不用新的「全部修好」摘要覆蓋它們；checkpoint commit 仍不是 review candidate。
- 安全邊界須同時保留合法正向與拒絕情境；例如同一 handoff 的所有消耗入口、
  logout／帳戶切換、跨 tenant／partner／entry／subject，及歷史資料歸屬。

### 驗證：測到正式行為

- 行為缺陷先以最小回歸案例或可重跑 probe 重現。案例須呼叫正式函式、API 或
  repository；證明舊候選因該缺陷失敗、修正版通過。缺套件或 fixture 錯誤不算
  重現成功。先後候選的案例、命令、版本與結果都要可追溯，且不得 reset 活躍工作樹。
- 外部邊界可以 mock，但必須說明模擬範圍；不能 mock 掉被驗證的邏輯。
  比較常數、`expect(true)`、自行複製業務 SQL／另造不符正式 migration 的資料表，
  都不能作為產品驗收證據。PG 行為須用正式 schema 與 production repository 路徑；
  UI 互動須核對真正可操作的元件及實際送出的契約。
- 選擇與變更相稱的 checks，等它們結束並讀結果。scoped pass 不代表完整回歸、
  DB、browser 或真實外部驗收通過。skip、未執行、失敗與通過分開記錄。
  文件／提示文字等低風險變更採內容、引用和既有適用檢查，不為了湊證據新增鏡像測試。
- 本 VM 的服務限制照常適用；需要 runtime／PG／browser 的項目使用既有授權
  hosted workflow。若無法重現，記錄缺少的具體條件與已有靜態證據，交 reviewer
  判定尚未滿足的驗收，不能聲稱測試通過或降低原驗收要求。

### 交接：證據與候選一致

在原 task 的驗收文件／review artifact 記錄下表，handoff 摘要引用它即可。
每個未解 finding 及每項 `required_acceptance` 都須有對應；純文件變更使用適用的
內容核對，非適用欄位須說明原因。

| Finding／驗收項                                | 原始碼依據與修改位置   | 舊版重現 → 修正版結果                     | 命令、退出碼、執行版本與證據位置                            | 未驗項與具體限制               |
| ---------------------------------------------- | ---------------------- | ----------------------------------------- | ----------------------------------------------------------- | ------------------------------ |
| 原 finding 編號或觸發情境／既有 acceptance key | 路徑、symbol、正式契約 | 舊／新 SHA 的實際結果；文件核對可標不適用 | 本機結果或 hosted run／job／artifact；pass／fail／skip 分列 | 所需環境或外部交付；不填假通過 |

- owner 核對本機完整 SHA、已推送遠端分支與 PR head 一致後，才以既有 `handoff`
  鎖候選。快速檢查通過即可交審，不必等待完整檢查；候選交審後保持不變，
  後續修正須走原退修／新候選流程，保留發布歷史。
- 本輪啟動的本機與快速檢查結果須讀完再交接；核准後才觸發的完整檢查可列
  pending，由派工器在核准後對同一 SHA 觸發並由原 GitHub bus 收錄結果，不建立
  相互等待的前置條件。CI 與 reviewer 最終結論須對應該候選；merge SHA 另記，
  不能冒充 candidate SHA。
- reviewer 逐項核對實際差異與證據（包含前輪已修項的回歸），不需等待完整檢查
  即可核准；核准後若完整檢查失敗，任務退回 owner 修正並重新交審。任務摘要、
  worker 終端 SUCCESS、commit 數量或舊 SHA 的綠燈都不是完成證據。報告任務則
  核對指定絕對路徑、內容 hash 及 handoff generation，沿既有 noncanonical
  lifecycle，不製造空 commit／PR。

### 同一缺陷連續兩輪退修

- 判準是相同觸發條件／失敗行為，在兩個相鄰候選的獨立 review 都未消除；
  finding 改名不重置計數，不同的新問題也不算同一缺陷。
- 第二輪 reviewer 在原 review artifact 補齊「候選 SHA、最小重現或精確靜態證據、
  實際呼叫路徑、預期／實際差異、修正邊界與必要回歸」，再用既有 `reopen` 退回。
  reviewer 不代寫產品碼、不修改候選；無法動態重現時明列缺條件，不假造證據。
- Supervisor 核對該定位與 owner 的下一個小修復單元、scope 及相依項，再讓原 owner
  續做。停止的是原封不動重送／盲目重試；保留 `in_progress` 和可執行工作，
  不因品質退修自動停用 provider、判定 quota 不足或要求使用者再授權。
- Supervisor 報進度時說明「哪些缺陷已由證據確認消除、哪些仍在修、哪些待驗」，
  並區分實作、review、CI／merge、acceptance；worker 存活不能代表交付合格。


## 1. Canonical Read Order

1. `AGENTS.md`
2. `docs/project/current-decisions.md`
3. `docs/README.md`
4. `docs/sd/README.md`
5. `docs/sd/sa-v1-gaps.md`
6. `docs/adr/`
7. `docs/collaboration/herdr-handoff.md`
8. `docs/collaboration/backlog.md`
9. `docs/sa/README.md`
10. `specs/README.md`

## 2. Conflict Precedence

1. Latest explicit user decision recorded in the repository
2. `AGENTS.md`
3. The canonical documents in section 1, in order
4. This guide and `tools/development-orchestrator/` skills (process only)

Unresolved business choices go to `docs/project/current-decisions.md`; implement configurable behaviour and
never mark a pending decision as approved.

## 3. Capability Lanes

- `Claude`: main implementation and architecture review (Anthropic account 1)
- `Claude2`: implementation, separate Claude account/quota
- `Codex`: contracts, schema, state system, acceptance
- `Codex2`: implementation/review, separate Codex account/quota
- `Pi`: pi coding agent; provider/model switchable
- `Gemini`: runtime packaging, CI/CD (requires gemini CLI on the host)

Owner and reviewer of a task are always different lanes (prefer different model families).

## 3.5 Two-Mode Supervisor

1. `discussion_planning`
2. `supervisor_managed_execution`

See `SUPERVISOR_OPERATING_MODEL.md`. This repository starts in `supervisor_managed_execution`
because its specifications and task packets are already accepted.

## 5. Candidate evidence and integration

- Follow the single [candidate lifecycle](tools/development-orchestrator/skills/candidate-lifecycle.md):
  `backlog/todo -> in_progress -> review -> integrating -> acceptance -> done`.
- The owner verifies and pushes the task commit, then supplies the full `CANDIDATE_SHA`,
  `CANDIDATE_BRANCH` and PR reference to `handoff` once fast checks pass (do not wait for full CI).
- Commit body trailers: `LLM-Agent: <lane>`, `Task-ID: <task-id>`, `Reviewer: <reviewer>`.
- The reviewer approves that exact `REVIEWED_SHA` without editing the candidate and without waiting for full CI.
- After same-SHA approval, the GitHub bus triggers full CI once (label `ci-full`) for the locked SHA.
  Auto-merge requires every required full-CI workflow and job to complete with `SUCCESS` for that exact SHA;
  skipped, neutral, cancelled, missing, mismatched, or lookup-failed results never merge.
- If full CI fails after approval, the task returns to `in_progress` for its owner to fix, push a new SHA,
  and re-handoff (which invalidates the prior approval and full-CI result and requires fresh review).
- The GitHub bus records matching candidate CI and merge. Never call `done` directly.

### Repository validation 與 Workbench browser 的觸發

- 功能分支只由 PR 觸發，只推送分支不會有 CI。交接前需要 hosted 結果時，先開草稿 PR：
  `gh pr create --draft --base dev`。草稿 PR 跑同一套檢查。
  Workbench browser 另須符合流程檔的 `paths`。PR 與 base 有衝突時 GitHub 不會執行，先解衝突。
- 審查前快速檢查通過即可交審，審查者不需等待完整檢查即可核准。核准後由派工器對該 SHA 加上 `ci-full`
  標籤觸發一次完整檢查（同一 SHA 重啟或重複輪詢不會重複觸發；已有同 SHA 完整成功結果時直接沿用）。
- 完整檢查合併門檻由 `tools/development-orchestrator/github_bus.py` 的明確清單把關：
  `Repository validation`（`validate`、`db-migration-lifecycle`、`db-repository-tests`）與符合 `paths` 時的
  `Workbench browser`（`workbench-browser`、`workbench-api-browser`）全部須為 `COMPLETED` + `SUCCESS`。
  只過快速檢查、略過、neutral、取消、缺工作、事件或版本不符、或查詢失敗時都不會合併。
- 未綁定看板任務卡的 PR 不會經過派工器，且 `dev` 沒有分支保護；合併前必須手動對該 PR 與 `dev` 的合併結果執行完整檢查並確認全數 `SUCCESS`，不得只憑快速檢查手動合併。
- 同一 PR 推送新版本會取消舊版本的快速與完整執行：快速 workflow 使用自己的 `fast-<PR>`
  群組；完整 run 使用 `full-<PR>-<head SHA>` 群組。每個 workflow 的 `cancel-stale-full`
  synchronize job 以 `actions: write` API 只取消同一 PR、同一 workflow、`pr-full` 且 head SHA
  不同的 queued／in-progress run，故不會反向取消同 SHA 的快速或完整檢查。fork PR 的 token 由
  GitHub 降為唯讀，該 job 只記錄無法取消的限制。不要重跑舊版本，它會反過來取消目前版本。
  已經有 `ci-full` 標籤的 PR 推送新 head 後，若要在審查前手動完整檢查，須先移除再重新加上標籤。
- dev 與 main 的每個 push 都各自跑完，不會互相取消。Workbench browser 同樣只看 `paths`。
- PR 執行測的是分支與 base 合併後的提交，GitHub 的 `head_sha` 仍是分支 head。引用時寫「PR 合併結果」，
  並附日誌中的「實際檢出 SHA」與「PR head SHA」，不可寫成直接檢出 head 的結果。
- 需要直接檢出指定 SHA 的正式收證，使用合併後 dev 的 push 執行與 merge SHA。

#### `CI-FAST-THEN-FULL-20261227` 切換紀錄與還原

此切換以 `ci-full` 的 `pull_request:labeled` 事件區分快速與完整驗證；它依賴現役派工器已
包含 `CI-FULL-GATE-DISPATCHER-20261227`（release history 的合併提交 `8817d0f5`）才可交審。

| 情境 | 修改前（PR #542 實測） | 切換後 |
| --- | --- | --- |
| 一般 PR 更新 | 非 DB unit `8623`、DB `1696`；`validate` 約 15 分鐘、`db-repository-tests` 約 13 分鐘，命中 Workbench paths 時兩個 browser jobs 共約 7 分鐘；另有既存 migration job。已知工作合計至少約 `28` 分鐘（命中 browser 時至少約 `35` 分鐘），未量測的 migration 另計。 | 非 DB unit `8627`（基線加本卡 4 項 CI contract test）、DB `1696`；`validate-fast` 保留文件／原檔、prototype、inventory、secret hygiene 與選案器選出的 unit tests。已實測兩次「未知範圍擴大為全跑」：PR #577 run `52121672848`（head `eb073346`）是 mode=`full`、`8625 passed`／`810.33s`、工作 `13 分 49 秒`；run `52128676943`（head `6ce22e30`）是 mode=`full`、`8626 passed`／`754.35s`、工作 `12 分 59 秒`。本候選的 hosted fast `52180454689` 為 `8627 passed`／`875.56s`、工作 `14 分 56 秒`。前兩者不是 selected 模式；第三者記錄的是本候選的 fast 成功，但 log 未作為 selected-mode 時間的證明。只改一份 docs 的 selected 選案（`41` 檔／`2470` 項）目前只有本機選案；依時間戳推估 selected pytest 約 `240` 秒，另有本機 selector `163` 秒，均非 hosted 實跑。故「5 分鐘內」是目標、非已證實 SLO。範圍無法安全判定時選案器改跑全部非 DB unit tests。快速 run 仍會把完整專用 job 顯示為 `SKIPPED`；派工器只接受同 SHA 的 `pr-full` run 中每一個必要 job `SUCCESS`，所以它們不會冒充通過。 |
| 核准後，或核准前人工先跑 | 每個 PR 更新直接執行完整組合 | 對同一 PR head 加一次 `ci-full`；`validate` 的完整 unit regression、`db-migration-lifecycle`、`db-repository-tests`，以及 paths 命中時兩個 Workbench jobs，維持原命令與測試清單。派工器以 operation key 防止同 SHA 重送，已有成功結果會沿用。 |
| `dev`／`main` push 與部署／收證 | 完整檢查 | 不變：push 仍執行原完整 `Repository validation`，Workbench browser 仍依原 paths 執行；本變更沒有取消任何 push、部署或收證觸發。 |

**既有 PR 與還原。** 切換前已在排隊或執行的 runs 不取消；它們保留原本的結果。切換後的開放
PR 需推送新 head 才會取得新的快速路徑；已核准或已加 `ci-full` 的候選維持原 SHA，直到其完整
結果收斂。若須還原，先停止對新候選交審並讓已加標籤的候選完成或明確退回 owner，再以一個
已審查的變更同時還原兩個 workflow（包括 labeled full 不取消同 SHA run 的 concurrency 條件）到前一版，並將派工器的 full-CI gate 改回相容模式／停止
對該版本加 `ci-full`。不可只還原 workflow 而保留 active full-CI gate：它會 fail-closed 地阻擋
合併，而不是把快速結果當成完整成功。還原後以一個草稿 PR 驗證一般 PR 再次跑完整組合，且
`dev`、`main` push 的完整 jobs 仍在。

#### `CI-FAST-THEN-FULL-20261227` 第三輪退修驗收證據

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| 第三輪 finding 1：更新只取消舊 SHA，並正確定位有 run-name 的 workflow | 兩份 workflow 的 `cancel-stale-full` 以 `WORKFLOW_PATH`／`.path` API 欄位篩選；`tests/ci/test_ci_fast_then_full_workflows.py` 執行內嵌 jq program | 舊版把 `$GITHUB_WORKFLOW`（workflow 名稱）比對 API `.name`，但 run-name 會讓 `.name` 與 `.display_title` 都成為 `pr-full <sha>`，故選不到任何舊 run。修正版固定以 workflow 檔案 `.path` 比對，並仍要求同 PR、`pr-full`、不同 head。 | `python3 -m pytest tests/ci/test_ci_fast_then_full_workflows.py -v`：測試以真實 API 欄位形狀執行 workflow 內嵌 jq，僅選同 workflow/PR 的舊 full；排除同 SHA、fast、label-only、其他 workflow／PR 與 push。 | 新候選 push 後仍需 hosted 觀察一次實際舊 full 取消；fork PR 因 GitHub token 限制不能自動取消舊 full。 |
| 第二輪 finding 1：更新只取消舊 SHA，不互相取消同 SHA fast/full | 兩份 workflow 的 head-SHA full concurrency、`cancel-in-progress` 與 `cancel-stale-full` API 篩選 | 舊 `6ce22e30` 讓 synchronize fence 與 `pr-full` 共用 `full-<PR>`；首次修正版雖改為 `full-<PR>-<head SHA>`，仍讓所有 PR 事件 `cancel-in-progress=true`。a007 的兩次 `ci-full` 標籤事件因此讓後者取消前者：Repository `52162719389`／Workbench `52162719310` 均 `CANCELLED`，兩個 cancel fence 均 `SKIPPED`；同 SHA 的第二次標籤 run `52162989493`／`52162989438` 成功。根因同時包括當時現役派工器僅以 API `.name` 等於 workflow 名稱辨識 run，遇到 run-name 覆寫而把成功 run 視為 missing，觸發第二次 `ci-full`。修正版只允許非 labeled PR 更新取消進行中 run；API 僅選同 workflow、同 PR、`pr-full`、不同 head 的 queued／in-progress run。 | `python3 -m pytest tests/ci/test_ci_fast_then_full_workflows.py -v`，exit `0`（4 passed）：核對 head-SHA 群組、labeled 不可取消、無 job concurrency、實際 jq 的 path／PR／head 篩選、取消 API 與 fork 唯讀分支。 | 現役派工器相容性修正不在本卡 write scope；必須由前置派工器卡合併並完成 release 換版後，驗證 `evaluate_full_ci_gate` 辨識 `pr-full` 並排除 fast／label-only。 |
| 完整工作、命令與測試數未減少 | `.github/workflows/repository-validation.yml` 的 `Full unit regression`、兩個 DB jobs；`.github/workflows/workbench-browser.yml` 的兩 browser jobs | 修改前後完整命令未變；非 DB `8623→8627`（本卡 4 項），DB `1696→1696` | `52121672848`（`8625`）與 `52128676943`（`8626`）皆為 full 選案模式；`52180454689` 為 `8627 passed`／`875.56s`／`14:56`。新候選完整 CI 僅能由 `ci-full` 觸發。 | 新候選完整 CI 與 browser（若 paths 命中）待前置派工器 release 換版、獨立審查核准與 hosted 結果。 |
| 快速檢查、未知範圍擴測與時間 | `scripts/ci_select_tests.py`、`validate-fast` | `52121672848` 是 full mode 而非 docs selected；`52128676943` 為 full mode、`8626 passed`。docs-only `41` 檔／`2470` 項與約 `240` 秒皆為本機選案／推估。 | 全跑 hosted：`52121672848` `8625 passed`／`810.33s`／`13:49`；`52128676943` `8626 passed`／`754.35s`／`12:59`。selected：本機 selector `163s`、selected pytest 約 `240s` 推估，尚無 hosted 結果。 | 5 分鐘是目標，非已證實 SLO。 |
| 只過快速檢查不會合併 | `github_bus.py` full gate（現役 release `54087340` 已含 `8817d0f5`）；workflow 的 fast/full job guards | fast run 的 `validate-fast` 成功、DB jobs skipped；full gate 要求 `validate`、兩 DB job，paths 命中時兩 browser jobs | `tests/ci/test_ci_fast_then_full_workflows.py` 和前置卡 `FullCiGateAndTriggerTests` 43 項（既有 reviewer 記錄）；PR #577 `52121672848`／`52125200827` | 新候選需經不同家族 review 與相同 SHA full CI，未以 fast success 宣告可合併。 |
| dev/main、部署與收證不減少／還原 | workflow `push` guards 與本節還原段落 | push 的 full condition 保留；取消 API job 限 PR synchronize，push 不作用。 | workflow contract tests（本候選結果見上項） | 未在本 VM 啟動服務、DB 或 browser；由 hosted workflow 收證。 |

**2026-12-28 交接前唯讀確認。** 現役派工器 release `54087340` 的歷史已含
前置卡合併提交 `8817d0f5`（`git -C <active-release> merge-base --is-ancestor
8817d0f5 HEAD`，exit `0`）。PR #577 的先前候選 `cbc8df52` 不重跑：其相同
head 的完整執行已留下 `Repository validation` `52141150670`（`validate`、
`db-migration-lifecycle`、`db-repository-tests` 皆 `SUCCESS`）與 `Workbench browser`
`52141150595`（`workbench-browser`、`workbench-api-browser` 皆 `SUCCESS`）。這兩筆
紀錄確認完整組合未縮減；快速與完整的分鐘數、selected 模式尚未 hosted 實測的限制，以及上述
還原步驟，均以本節表格為準。這是交接可追溯紀錄，不重送舊 SHA 的 CI，也不變更已核准的
workflow 或測試邏輯。a007 的 `52162989493` 與 `52162989438` 是同 SHA 的完整成功
證據，但因先前同 SHA 的 `52162719389`／`52162719310` 被 workflow concurrency 取消，
不能作為「無取消紀錄」的新候選；本輪修正後會以新 SHA 重新取得快速檢查與獨立審查。

## 6. Status Commands

```bash
python3 tools/development-orchestrator/bin/ai_status.py prompt
./tools/development-orchestrator/bin/ai-status.sh sync
AI_NAME="$TASK_OWNER" "$STATUS_CLI" start "$TASK_ID" "Current repair unit"
AI_NAME="$TASK_OWNER" "$STATUS_CLI" progress "$TASK_ID" "Verified finding and remaining work"
AI_NAME="$TASK_OWNER" CANDIDATE_SHA="$FULL_SHA" CANDIDATE_BRANCH="$PUSHED_BRANCH" PR_URL="$PR_URL" \
  "$STATUS_CLI" handoff "$TASK_ID" "$TASK_REVIEWER" "Evidence artifact; pending hosted checks"
AI_NAME="$TASK_REVIEWER" REVIEWED_SHA="$FULL_SHA" "$STATUS_CLI" approve "$TASK_ID" "Same-SHA review evidence"
```
