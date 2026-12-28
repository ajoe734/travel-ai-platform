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

功能分支推送後要有 PR 才會執行 CI。可先用 `gh pr create --draft --base dev` 開草稿，
有合併衝突須先解決。PR 測試的是與 base 合併的結果，引用日誌時同列「PR head SHA」和
「實際檢出 SHA」。需要直接檢出指定提交的收證，使用合併後 `dev` 的 push 與 merge SHA。

| 事件 | 執行內容 |
| --- | --- |
| PR 開啟、更新、重開 | `pr-fast <head_sha>` 的 `validate-fast` 檢查原檔、連結、格式、Python 與原型語法、Node 回歸、OSS 清單和敏感資訊。以合併提交的 `HEAD^1` 選出受影響的非 DB 測試，至少兩個檔案時由 `--parallel-selected` 分兩組，兩組都須成功。取不到差異、共用依賴、未知影響或選不到測試時，整批執行原非 DB 命令。 |
| PR 加上 `ci-full` | `pr-full <head_sha>` 執行 `validate`、`db-migration-lifecycle`、`db-repository-tests`。命中既有 `paths` 時還須執行 `workbench-browser` 與 `workbench-api-browser`。 |
| 其他標籤 | `pr-label-only <head_sha>` 不啟動測試。快速或無關標籤的執行中，GitHub 可能列出 `SKIPPED` 的完整工作，不計為完整檢查成功。 |
| `dev` 或 `main` 的 push | 每次 push 以各自的 `run_id` 執行原完整檢查，Workbench 沿用原路徑條件。 |

快速檢查成功即可交審。核准後派工器以儲存庫、PR、SHA 和觸發方式記錄送出意圖。
它會等候已啟動的完整檢查或沿用同版成功結果，重新輪詢或重啟不會再次加標籤。
[完整檢查門檻](tools/development-orchestrator/docs/full-ci-gate.md)要求同一 PR、分支、head 和
事件的最新必要流程及各工作皆為 `COMPLETED` 和 `SUCCESS`。只有快速成功、略過、取消、
neutral、缺項、版本不符或查詢失敗均不能合併。未綁定看板的 PR 沒有派工器代查，
合併前須對該 PR 與 `dev` 的合併結果人工觸發並逐項確認完整檢查通過。

- **手動預跑**　高風險變更先確認 PR head 和該版的 Actions 紀錄。尚無完整執行才用
  `gh pr edit <PR> --add-label ci-full`。若標籤是舊版留下，先用
  `gh pr edit <PR> --remove-label ci-full`，再對新 head 加一次。同版手動移除再加會建立新事件，
  不可用來輪詢。完整檢查失敗後，修正並推送新版本，重新交審。
- **取消舊版**　新提交透過 `fast-<PR>` 取代舊快速執行。完整組依流程、PR 和 head 分開，
  標籤事件不取消正在執行的同版檢查。只有 Repository validation 的 `validate` 工作有
  `actions: write`。僅在 checkout 前的 `cancel-stale-full` 步驟匯出 `GH_TOKEN`，
  checkout 關閉憑證保存，DB 與瀏覽器工作維持唯讀。此步驟在 `synchronize` 時
  分頁核對兩個流程的路徑、PR 事件、編號、標題、狀態及 SHA，每次取消前重查 PR head。
  即使新版移除了所有 Workbench 變更，仍能取消舊瀏覽器執行。fork 的唯讀權杖無法取消舊完整檢查，摘要會記錄限制。
- **既有 PR**　讓切換前排隊或執行中的檢查跑完。保留已交審候選的 SHA，派工器可辨識原流程的
  靜態名稱。下一次推送新提交才切換到快速檢查。不要重跑舊版。
- **還原**　先讓已送出的候選完成或依流程退回。從當時的 `dev` 開還原 PR，反向套用本卡的
  合併差異，連同兩份流程、選案器選項、測試與本節一起還原，保留後續無關變更。
  比對 `324de116` 的原完整工作與路徑，維持派工器完整門檻。由獨審及 CI 核對還原 PR 的
  三項或五項完整工作，合併後再確認 `dev` push 與下一張草稿 PR 各自有完整結果。
  不改分支保護、不停止已在執行的工作。

#### `CI-FAST-THEN-FULL-20261227` 退修與驗收

[原 PR #577](https://github.com/ajoe734/travel-ai-platform/pull/577) 的 `8856ec09` 與
`origin/dev@324de116` 合併為 `e7d272d9`，換負責人後由
[PR #597](https://github.com/ajoe734/travel-ai-platform/pull/597) 接續。以下為 PR 合併結果或明列的本機檢查。

**完整清單與測試數**　對兩份 YAML 的 `push`、15 條 Workbench 路徑、`validate` 的完整命令
及其餘四個工作逐項比對，完整執行的命令相符。以 `db/requirements.txt` 安裝的 pytest 8.3.4
執行 `python3 -m pytest --collect-only -q tests --ignore=tests/db` 和
`python3 -m pytest --collect-only -q tests/db`，退出碼均為 0。比對時將參數中的隨機 UUID 與
當前提交縮寫正規化，原有案例都在。收集數與 hosted 通過數分列。

| 完整工作 | 修改前 `324de116` | 修改後 `8ff56166` | 核對依據 |
| --- | --- | --- | --- |
| `validate` | 非 DB 8,699 | 8,711，增加 8 項流程與 4 項選案執行測試 | `pytest tests --ignore=tests/db -v`。另有原型 18 項、清單 12 項、前端 11 項，均保留原命令，未加算進 pytest。 |
| `db-migration-lifecycle` | 升至 0013 後驗證資料與回滾、空庫升級、完整回滾、重建 | 相同 | SQL 遷移、狀態與筆數斷言，無 pytest 數量 |
| `db-repository-tests` | 1,716 | 1,716 | `pytest tests/db -v`，PostgreSQL 16 |
| `workbench-browser` | 63 | 63 | 三種引擎各 21 例 |
| `workbench-api-browser` | 102 | 102 | 三種引擎各 27 桌面、7 觸控案例，保留兩工作原有的反例與收證步驟 |

**PR 執行時間**　由 `gh api repos/{owner}/{repo}/actions/runs/<id>/jobs` 加總每個工作的
`completed_at - started_at`，以下以分、秒表示。排隊時間、SKIPPED 工作不計，這個總和不同於等待時間
或計費分鐘。前三欄完整工作依序為驗證、遷移、DB 測試。下表按 PR 的單一版本列出，取消實驗另計。

| PR 與合併檢出（head → checkout） | 快速含取消步驟 | 驗證 | 遷移 | DB | 兩項瀏覽器 | 合計 | Actions run |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| 修改前 #542 `d3e61b11→31dd34d0` | — | 15:54 | 0:30 | 13:01 | 2:46 + 5:48 | 37:59 | `51976847574`、`51976847579`，當時為 7,629／1,513 項 |
| 修改前 #575 `cd981c3f→5a07a422` | — | 17:58 | 0:29 | 20:25 | 2:41 + 8:47 | 50:20 | `52396612269`、`52396612710`，8,699／1,716 項 |
| #577 修訂中 `8856ec09→5e7bb1cd` | 11:49 | — | — | — | — | 11:49 | `52183484069` 第 2 次、`52183484056`，非 DB 擴測 8,627 項，未跑完整流程 |
| #597 手動預跑 `8f810145→2122883e` | 12:11 | 15:13 | 0:28 | 19:38 | 2:15 + 8:17 | 58:02 | `52407622867`、`52407801610`、`52407801388`，8,707／1,716 項 |

#597 的取消實驗先在 `e7d272d9` 加標籤。確認快速 `52407243935`、完整
`52407591090` 和 `52407591054` 已建立才推送 `8f810145`。
[取消工作 162111587830](https://github.com/ajoe734/travel-ai-platform/actions/runs/52407622867/job/162111587830)
記錄兩筆取消請求，三個舊 run 均為 `CANCELLED`，共耗 6:08（含已完成的遷移）。
新 head 快速執行期間，移除上版的標籤並重新加上一次。三個新 run 皆為第 1 次執行，
沒有互相取消。快速執行因共用流程檔而擴為全部非 DB 測試，`validate-fast` 12:05
（pytest 8,707 項、709.78 秒）另加取消工作 0:06。
跟 #575 的更新相比，#597 這次只跑快速可少用 38:09。手動補跑完整的五項工作耗時 45:51，
該版合計比 #575 多 7:42。#597 這兩版含舊版取消實驗共 64:10，後續候選另計。
各版的程式量和執行環境不同，上述差距僅代表這組樣本。

**本機選案實跑**　以 `ci.select(ci.Repository(ci.ROOT), [ci.Change("M", "docs/project/current-decisions.md", "100644")])`
模擬只改文件，實際執行所選的相同 41 檔。下列時間不含其他流程步驟，仍超過 5 分鐘目標。

| 版本與執行方式 | 選案 | pytest | 合計 | 結果 |
| --- | ---: | ---: | ---: | --- |
| `e7d272d9` 依選案清單單程序 `python3 -m pytest -q` | 97.75 秒 | 531.64 秒 | 10:29 | 2,472 通過，退出 0 |
| `2e82bb70` 同樣的輸入，`ci.run_tests` 開啟 `--parallel-selected` | 94.05 秒 | 304.06 秒 | 6:38 | 1,189 + 1,291 通過，退出 0。多 8 項本卡回歸，兩組都已結束 |

並行只改執行順序，沒有調整選案規則。隔離庫以兩個實際 pytest 程序驗證各檔只執行一次，
任一組失敗都傳回非零，未知範圍仍以單一原命令完整收集。`8ff56166` 執行
`python3 -m pytest -q tests/ci`，650 項通過，耗時 205.87 秒，退出 0。

**退修追蹤與驗收表**　歷次審查見 #577。該 PR 的 `cbc8df52` 曾以 `52141150670`、
`52141150595` 通過五項工作。本次接手未重送舊版。隔離測試僅模擬
外部查詢、送出或核准，未改動正式核准與合併狀態。

| 退修或驗收項 | 程式與依據 | 舊版重現與修正結果 | 執行與證據 | 未驗項與限制 |
| --- | --- | --- | --- | --- |
| 前置換版、Antigravity 第 2 項 | `github_bus.py` 的 `_workflow_matches_spec`、`evaluate_full_ci_gate` | 舊派工器 `54087340` 只認靜態名稱。將 #577 的 REST runs 與 GraphQL checks 固定在 head `a0077f0e` 重播會回傳 `missing_workflow_run`，未觀測逾時會重加標籤。現役版按路徑和動態名稱辨識 `52162989493`／`52162989438`，重播結果為 `satisfied=True`。 | 2026-12-29 台北時間唯讀核對 `.artifacts/releases/active`、release 記錄和 Supervisor PID 3640824 同指 `62d8426d`。前置卡 `CI-FULL-GATE-DISPATCHER-20261227` 的 `git merge-base --is-ancestor 8817d0f5 62d8426d` 退出 0。 | 歷史重播保留當時執行資料，未重新核准舊版。 |
| Claude 前兩輪取消問題、Antigravity 第 1 項 | 兩流程的 `concurrency` 及 `cancel-stale-full` | `eb073346` 更新碰不到舊 full，`6ce22e30` 共用群組導致互相取消。`a0077f0e` 兩次標籤使 `52162719389`／`52162719310` 取消。`11f658f5` 用靜態名稱比對，兩流程各選到 0 筆。以 #577 的 `.name == .display_title == pr-full <sha>` 資料改比對 `.path` 可各找到 2 筆。另修正 `8856ec09` 舊同步事件仍可能取消新 head 的情況。 | #597 舊版取消及同版並存實測見上表。`8ff56166` 的 `python3 -m pytest -q tests/ci/test_ci_fast_then_full_workflows.py` 8 項通過，退出 0。執行原 Bash 與 jq 覆蓋分頁、同版、其他 PR、其他流程、push、fork、重跑與取消競態。 | fork 僅能記錄限制。 |
| 完整工作清單與測試數 | `test_manifest_matches_repository_workflow_files`、兩份 YAML | `ee21ec50` 多列一個取消工作導致清單比對失敗。`8ff56166` 把取消移入 `validate` 檢出前，保留原三項工作。與 `8f810145` 比對，取消的 Bash 與環境變數相同。 | `PYTHONPATH=tools/development-orchestrator python3 -B -m unittest test_github_bus -q` 120 項通過，含 `FullCiGateAndTriggerTests` 51 項。完整命令與原案例逐項比對見上表。 | 取消實測在移入步驟之前，變更後由本機回歸及交審候選快速檢查驗證。 |
| Claude 歷次分鐘數及 Antigravity 第 3 項 | `validate-fast` 及 `scripts/ci_select_tests.py` 的 `run_tests` | #577 三次均為 `full` 擴測。早期 41 檔／2,470 項、240 秒的推估未用作實測。 | `52121672848`（`eb073346→b5c86d9d`）8,625 項、pytest 810.33 秒、工作 13:49。`52128676943`（`6ce22e30→1e50b9a4`）8,626 項、754.35 秒、12:59。`52180454689`（`11f658f5→ceb7d7c2`）8,627 項、875.56 秒、14:56。 | 本機選案與 hosted 擴測分列於上表，5 分鐘目標未達。 |
| 只過快速不能合併、同版去重與手動預跑 | 現役 `_non_full_run`、`evaluate_full_ci_gate` 和 `trigger_candidate_full_ci` | #577 `8856ec09` 的快速成功、DB 略過，完整門檻回傳 `missing_workflow_run`。#597 `8f810145` 手動完整執行時為 `run_observed`，成功後為 `all_required_workflows_succeeded`。 | 讀取 #597 真實 PR 結果，隔離模擬核准並重新載入狀態，結果為 `reused_existing`。執行中、成功後的兩次探測，各送出 0 次標籤。現役 `62d8426d` 的 `FullCiGateAndTriggerTests` 50 項通過，含拒絕僅快速合併與重啟防重送。 | 正式核准等待獨審。 |
| 主分支、部署、收證與還原 | 兩份 YAML、`scripts/full_v1_evidence.py::fetch_github_ci_logs` | 保留兩個 push 分支、工作名稱、路徑與上傳步驟。取消只處理 PR，未改部署與手動收證。 | 核對原命令及工作流檔名、push SHA 和工作名稱的查詢方式。還原步驟見本節。 | 本 VM 未啟動資料庫或瀏覽器，未部署或操作真實供應商。 |
| 同一 SHA 的獨審、完整 CI 和合併 | #597 綁定 `codex/ci-fast-then-full-20261227` | 保留 #577 原分支與退修紀錄。 | 最終 head、快速執行和本機結果記在原卡交審紀錄，交 Antigravity 獨審該 SHA。 | 核准後由派工器記錄同版完整 CI 和合併。中間版不能替代交審候選。 |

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
