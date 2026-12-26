# CI-FAST-THEN-FULL-20261227 解阻診斷紀錄

## 摘要結論

- 父卡 `CI-FAST-THEN-FULL-20261227` 的兩項前置依賴（`CI-DEDUPE-PUSH-PR-20261227`、`CI-FULL-GATE-DISPATCHER-20261227`）均已 `done` 且合併至 `origin/dev`。最新唯讀覆核時間：`2026-12-26T20:38:25Z`，基線 `origin/dev`：`8f7fbffade90bc0c053c2eb570c1b0ef26b586ca`。
  1. **卡點 1（硬前提，已解除）**：原現役派工器 PID `1462802` 於 `2026-12-26T19:41:19Z` 因 `worker changed during activation` 安全回滾後，主機已於 `2026-12-26T20:12:06.971214+00:00` 完成換版；目前唯一執行中的 `supervisor_runtime.py` 行程 PID `1767416` 已載入 `orchestrator-8817d0f51423e85b2d7dee305d22cb49b625bc70`（含 PR #543 合併提交 `8817d0f51423e85b2d7dee305d22cb49b625bc70`），心跳持續推進至 `2026-12-26T20:38:24Z` 且已實際派工。
  2. **卡點 2（仍未解除，唯一剩餘卡點）**：重疊 `write_scopes` 之子開發卡 `CI-FAST-THEN-FULL-20261227-DEV`（[PR #546](https://github.com/ajoe734/travel-ai-platform/pull/546)，owner `Claude`，reviewer `Codex`）仍為 `in_progress`。最新候選已推至 `6b2c1034a627d872965b1e86f1f52868f2f72986`，但尚未重新交審、尚未獲 `Codex` 同版核准、尚未完成全部 hosted 檢查與合併至 `origin/dev`。在 PR #546 合併前，**不得**提前解除母卡 `CI-FAST-THEN-FULL-20261227` 或平行修改 `scripts/ci_select_tests.py`、`tests/ci/test_ci_select_tests.py`。
- **原稿接回與推送能力紀錄**：
  - 歷史限制（保留）：原 `Antigravity2` 執行環境位於隔離 `HOME=/home/hsinping_hung_cctech_support_com/.gemini-agy2`，缺少 Git credential helper、SSH key 與 `gh` 登入，導致先前本地提交 `56c730e303f8abc475132772abd6ce8d8e44a396` 無法非互動推送或建立 PR，遂改以 `blocker` 落盤。
  - 本輪接回：`Antigravity` 在分支 `antigravity/ci-fast-then-full-20261227-unblock-manual-unblock` 以 fast-forward 保留原提交 `56c730e303f8abc475132772abd6ce8d8e44a396` 祖先（無 reset、無 rebase、無 force push），確認 `origin/dev` 已在祖先鏈上；並已實測 `gh auth status`（帳號 `ajoe734`，具 `repo`、`workflow` scope）與 `git push --dry-run origin HEAD:refs/heads/antigravity/ci-fast-then-full-20261227-unblock-manual-unblock` 成功，具備實際推送與開 PR 能力。
- 本輪僅更新本文件，未切換 `.artifacts/releases/active`、未重啟派工器、未修改選案器／產品碼／workflow／指南，亦未跨卡改寫母卡 `CI-FAST-THEN-FULL-20261227`。

## 卡點 1：現役派工器換版紀錄（已解除）

### 依賴、版本與唯一租約核對（`2026-12-26T20:38:25Z`）

| 項目 | 狀態／值 | 核對依據 |
| --- | --- | --- |
| `CI-DEDUPE-PUSH-PR-20261227` | `done`（PR #542，head `d3e61b11fa0f314b1913fe12ede25066a0b6f3a5`，merge `42bd8fa57851d659fcc24d19dc97ac23fbaa36c7`） | `ai-status.sh show CI-DEDUPE-PUSH-PR-20261227` |
| `CI-FULL-GATE-DISPATCHER-20261227` | `done`（PR #543，head `d8837a7f67971a7239125fc72e20173d791cd05d`，merge `8817d0f51423e85b2d7dee305d22cb49b625bc70`，合併於 `2026-12-26T19:17:19Z`） | `ai-status.sh show CI-FULL-GATE-DISPATCHER-20261227` |
| `.artifacts/releases/active` | `/home/hsinping_hung_cctech_support_com/workspace/travel-ai-platform/.artifacts/releases/orchestrator-8817d0f51423e85b2d7dee305d22cb49b625bc70` | `readlink -f .artifacts/releases/active` |
| `.artifacts/orchestrator-release.json` | `active`: `orchestrator-8817d0f51423e85b2d7dee305d22cb49b625bc70`（`activated_at`: `2026-12-26T20:12:06.969894+00:00`）；`previous`: `["orchestrator-42bd8fa57851d659fcc24d19dc97ac23fbaa36c7", "orchestrator-e8baf25b79a0f034582ab1729f9dd86e3bc03621"]` | 唯讀讀取 `.artifacts/orchestrator-release.json` |
| 唯一租約與執行中行程 | `.orchestrator/supervisor.pid` = `1767416`；行程清單僅 1 個 `supervisor_runtime.py`（PID `1767416`，PPID `1411` `hc-hold-fd9ed9db.service`，啟動時間 `Sun Dec 27 04:12:07 2026`／`2026-12-26T20:12:08Z`），執行 `orchestrator-8817d0f51423e85b2d7dee305d22cb49b625bc70/tools/development-orchestrator/control_plane/runtime/supervisor_runtime.py` | `.orchestrator/supervisor.pid`、`ps -eo pid,ppid,stat,lstart,args` |
| 心跳與狀態摘要 | `lifecycle: "running"`、`started_at: "2026-12-26T20:12:08Z"`、`last_heartbeat_at: "2026-12-26T20:38:24Z"`（較先前 `20:35:09Z`、`20:35:56Z` 持續推進）、`last_pid: 1462802`、`stopped_at: "2026-12-26T20:12:07Z"`、`stop_reason: "signal:SIGTERM"`（`stop_signal: 15`） | 唯讀讀取 `.orchestrator/state-digest.json` |
| 執行版核對與派工證據 | `pid: 1767416`、`loaded: "8817d0f51423e85b2d7dee305d22cb49b625bc70"`、`owner: "hc-hold-fd9ed9db.service"`、`advancing: true`、`tasks.CI-FULL-GATE-DISPATCHER-20261227.included: true`、`heartbeat_advancing: true`、`can_request: false`；`dispatch`: `claude-20261226T201215Z-480db6ff`（`CI-FAST-THEN-FULL-20261227-DEV`）；`state-digest.json` 同時顯示 5 個執行中 worker（含本解阻卡 `antigravity-20261226T203419Z-8ba4d8bf`、`FV1-RAG-ANSWER-QUALITY`、`VOICE-E2E-TRAVEL-01-DEV-71`、`FV1-UI-THREAD-CONTENT-DEV`） | 唯讀讀取 `~/.local/state/development-supervisor/runtime-release.json` 與 `.orchestrator/state-digest.json` |
| 祖先關係檢查 | `git merge-base --is-ancestor 8817d0f51423e85b2d7dee305d22cb49b625bc70 8817d0f51423e85b2d7dee305d22cb49b625bc70` → rc `0`；`git merge-base --is-ancestor 8817d0f51423e85b2d7dee305d22cb49b625bc70 origin/dev` → rc `0`（歷史舊版 `42bd8fa5...` 不包含 `8817d0f5...`，rc `1`） | canonical repo 唯讀檢查 |

### 歷史自動換版回滾與成功切換時間軸

依據 `.artifacts/.orchestrator/release-lifecycle.jsonl`、主機 `~/.local/state/development-supervisor/history.jsonl`、`~/.local/state/development-supervisor/runtime-release.json` 與 `.orchestrator/state-digest.json` 唯讀查證：

1. `ts=1798313369`：`dev-supervisor` 首次提交 `#543` 換版請求，暫停各 lane 新派工 600 秒（`stage: "waiting_idle"`），保留在途工作。
2. `ts=1798313861`／`2026-12-26T19:40:47.697397+00:00`：建立 `.artifacts/releases/orchestrator-8817d0f51423e85b2d7dee305d22cb49b625bc70` 並通過 `release-lifecycle.py activate` 全套測試驗證（`verified: true`），`active` 指標切至 `orchestrator-8817d0f51423e85b2d7dee305d22cb49b625bc70`。
3. 同輪於 `runtime_release.py:activate()` 重啟前檢查遇到 `activation_error: "worker changed during activation"`，未中斷 PID `1462802`，並於 `2026-12-26T19:41:19.086022+00:00` 自動回滾 `active` 至 `orchestrator-42bd8fa57851d659fcc24d19dc97ac23fbaa36c7`（`verified: true`）。
4. `2026-12-26T19:49:39Z` 覆核時 `~/.local/state/development-supervisor/runtime-release.json` 仍為 `loaded: "42bd8fa57851d659fcc24d19dc97ac23fbaa36c7"`、`target: "8817d0f51423e85b2d7dee305d22cb49b625bc70"`、`included: false`、`can_request: true`、`approval_pending: true`，且已有新的 `pending`（`stage: "waiting_idle"`，停派至 unix timestamp `1798315142.75`，等待在途工作結束）。當時 `interrupts` 名單包含 `antigravity2-20261226T194447Z-c0194d4b`、`VOICE-E2E-TRAVEL-01-DEV-71`、`FV1-RAG-ANSWER-QUALITY`、`codex-20261226T194611Z-238c0e19`。
5. `2026-12-26T20:12:06.971214+00:00`（補記）：`.artifacts/.orchestrator/release-lifecycle.jsonl` 記錄正式將 `active` 由 `orchestrator-42bd8fa57851d659fcc24d19dc97ac23fbaa36c7` 切換至 `orchestrator-8817d0f51423e85b2d7dee305d22cb49b625bc70`（`mode: "activate"`、`verified: true`）。
6. `2026-12-26T20:12:07Z`–`2026-12-26T20:12:08Z`（補記）：舊 PID `1462802` 經 `signal:SIGTERM`（15）平順停止，新 PID `1767416` 於 `hc-hold-fd9ed9db.service` 下以唯一租約啟動並載入 `8817d0f51423e85b2d7dee305d22cb49b625bc70`。截至 `2026-12-26T20:38:24Z`，心跳持續推進且已正常派工 5 個執行中 worker。

Worker 依規定未自行切換 `.artifacts/releases/active`、未呼叫 `release-lifecycle.py activate`、亦未重啟派工器；本項換版由原生受控流程完成。

## 卡點 2：重疊範圍之子開發卡 `CI-FAST-THEN-FULL-20261227-DEV` 尚未完成複審與合併

- 任務：`CI-FAST-THEN-FULL-20261227-DEV`（owner `Claude`，reviewer `Codex`，[PR #546](https://github.com/ajoe734/travel-ai-platform/pull/546)）
- 範圍重疊：`write_scopes` 為 `scripts/ci_select_tests.py` 與 `tests/ci/test_ci_select_tests.py`，與父卡 `CI-FAST-THEN-FULL-20261227` 的 `scripts/`、`tests/ci/` 重疊。本解阻卡未修改該兩檔，不與 `Claude` 產生寫入衝突。

### 候選演進與退修／檢查現況（`2026-12-26T20:38:25Z`）

| 候選 SHA | 狀態／事件 | 驗證／審查證據 |
| --- | --- | --- |
| `b28b9c77d1040dd66410185eef3dd726d0be241b` | `2026-12-26T19:45:26Z` 遭 `Codex` 首輪審查退修（`reopen`） | hosted run `51994022399` 三項通過；退修三項可重現漏選：(1) 根目錄及萬用樣式 `Path(".").rglob("*.md")`、`glob.glob("**/*.md", recursive=True)`；(2) 多參數常數路徑 `Path("docs", "guide.md").read_text()` 且於隔離區被靜默略過；(3) 單段常數模組動態匯入 `importlib.import_module("helper")`（並需同測 `__import__`） |
| `56c2cc259259155e2a37b3a54c7341fcd58c91d9` | `2026-12-26T20:01:46Z` `progress` | 修正上述三項漏選（根目錄列舉、常數組路徑、常數模組名稱），`tests/ci` 本機 137 件通過 |
| `6b2c1034a627d872965b1e86f1f52868f2f72986`（目前 PR #546 head） | `2026-12-26T20:26:20Z` `progress`；任務仍為 `in_progress`（`candidate_sha: null`、`reviewed_sha: null`、`ci_status: null`、`merge_sha: null`） | 另補列舉函式別名與常數組字串路徑漏選，`tests/ci` 本機 154 件通過；`Claude` 正執行 6 組選案對照與 20 項變異檢查（隔離複本） |

### PR #546 與 hosted run `52003627036` 即時狀態（`2026-12-26T20:38:25Z`）

- PR 狀態：`OPEN`、`mergedAt: null`、`mergeStateStatus: "UNSTABLE"`、`reviewDecision: ""`、`reviews: []`、`headRefOid: "6b2c1034a627d872965b1e86f1f52868f2f72986"`。
- Hosted [run 52003627036](https://github.com/ajoe734/travel-ai-platform/actions/runs/52003627036)（`Repository validation`，`event: "pull_request"`，PR 合併結果，對應 `headSha: "6b2c1034a627d872965b1e86f1f52868f2f72986"`，`status: "in_progress"`）：
  - `db-migration-lifecycle`：`COMPLETED` / `SUCCESS`（`2026-12-26T20:24:22Z` → `2026-12-26T20:24:51Z`）
  - `db-repository-tests`：`COMPLETED` / `SUCCESS`（`2026-12-26T20:23:52Z` → `2026-12-26T20:36:00Z`）
  - `validate`：`IN_PROGRESS`（`2026-12-26T20:24:18Z` 啟動，目前步驟 `ENG-09 secret hygiene and unit regression`）

### PR #546 尚缺事項

1. `Claude` 讀完 6 組選案對照、20 項變異檢查（隔離複本）與 run `52003627036` 的 `validate` 結果，更新 PR #546 驗收表（逐項列出退修反例前後對照）。
2. 以 `6b2c1034a627d872965b1e86f1f52868f2f72986`（或後續新修版本）正式 `handoff` 給 `Codex`。
3. `Codex` 對該候選 SHA 完成獨立複審與核准（`approve`）。
4. 同 SHA 必要完整檢查全數 `SUCCESS`（派工器依 `#543` 新閘門驗證）。
5. PR #546 合併至 `origin/dev`，`CI-FAST-THEN-FULL-20261227-DEV` 狀態轉為 `done` 且 `scripts/ci_select_tests.py`、`tests/ci/test_ci_select_tests.py` 落入 `origin/dev`。

在子開發卡完成上述事項前，父卡不應解除阻塞或平行改寫 `scripts/`、`tests/ci/`。

## 驗收與證據對照表（`AI_COLLABORATION_GUIDE.md` §0.7）

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| Diagnose why the dependency-ready parent remains blocked | `.artifacts/releases/active`、`.artifacts/orchestrator-release.json`、`.artifacts/.orchestrator/release-lifecycle.jsonl`、`.orchestrator/supervisor.pid`、`.orchestrator/state-digest.json`、`~/.local/state/development-supervisor/runtime-release.json`、`ai-status.sh show`、PR #546 與 run `52003627036` | 卡點 1 由回滾（PID `1462802` / `42bd8fa5...`）更新為已載入並推進（PID `1767416` / `8817d0f5...`）；卡點 2 維持未解除（PR #546 最新 `6b2c1034...` 尚未交審／複審／合併） | `readlink -f`、`ps -eo`、`git merge-base --is-ancestor`、`ai-status.sh show`、`gh pr view 546`、`gh run view 52003627036` 均唯讀執行成功；覆核時間 `2026-12-26T20:38:25Z`，基線 `origin/dev` `8f7fbffade90bc0c053c2eb570c1b0ef26b586ca` | PR #546 的 `validate` job 與選案對照／變異檢查仍在進行中，未標記通過；未另查 `journalctl` 系統日誌 |
| Make only the task-scoped change needed to unblock or document the remaining blocker | 僅更新 `support/unblock/CI-FAST-THEN-FULL-20261227/CI-FAST-THEN-FULL-20261227-UNBLOCK-MANUAL-UNBLOCK.md` | 不適用（純文件更新，保留原稿 `56c730e303f8abc475132772abd6ce8d8e44a396` 祖先與歷史回滾紀錄） | 差異檢查、`scripts/validate_repository.py`、`scripts/check_secret_hygiene.py` 詳見下節「靜態驗證與正式提交檢查紀錄」 | 未切換 release、未重啟派工器、未修改選案器／產品碼／workflow／指南 |
| Produce task-scoped commit/push/PR evidence for any canonical change | 分支 `antigravity/ci-fast-then-full-20261227-unblock-manual-unblock`（祖先含 `56c730e303f8abc475132772abd6ce8d8e44a396` 與 `origin/dev`） | 舊環境 `Antigravity2` 因隔離 `HOME` 無法推送（exit `128`）→ 本環境 `Antigravity` 已驗證 `gh auth status`（`ajoe734`）與 `git push --dry-run` 成功 | 提交後執行普通 non-force `git push`、對 `dev` 建立 PR 並核對本機／遠端／PR head SHA 一致，再以 `handoff` 交 `Codex` 獨審；完整 `CANDIDATE_SHA` 與 PR URL 見 `ai-status.sh show CI-FAST-THEN-FULL-20261227-UNBLOCK-MANUAL-UNBLOCK` | 本文件撰寫當下 hosted CI 與 `Codex` 獨審尚未完成（交審後為 pending，由 GitHub bus 收錄） |
| Update the parent task with the concrete unblocked next step | 遵循單任務寫入保護，不跨卡改寫母卡 `CI-FAST-THEN-FULL-20261227`；將解除狀態、維持 `blocked` 警示與 5 項接回步驟寫入本檔下節 | 不適用（遵循單卡寫入邊界） | 參見下節「母卡解除阻塞條件與具體接回步驟」；`ai_status.py` 第 1276–1345 行與 `transition_after_merge` 行為已唯讀核對 | PR #546 合併前母卡必須維持 `blocked`（整合本卡時須帶 `PARENT_STATUS=blocked`、`PARENT_WAITING_FOR=Claude`） |

## 靜態驗證與正式提交檢查紀錄

以下檢查於本文件完成編輯後、提交前實測（純文件靜態驗證；未執行產品 pytest、PostgreSQL、瀏覽器或真實供應商驗收）：

- `git diff --check`：exit `0`（無空白／衝突標記問題；暫存後另以 `git diff --cached --check` 覆核）。
- `python3 scripts/validate_repository.py`：exit `0`（`Repository checks: passed`，12 原檔、1612 連結、5 JavaScript scripts）。
- `python3 scripts/check_secret_hygiene.py`：exit `0`（`secret hygiene passed`）。
- 正式提交與祖先檢查：`git merge-base --is-ancestor 56c730e303f8abc475132772abd6ce8d8e44a396 HEAD`、`git merge-base --is-ancestor origin/dev HEAD`、`git diff --name-only origin/dev...HEAD`（僅本文件）、提交 trailers（`LLM-Agent: Antigravity`、`Task-ID: CI-FAST-THEN-FULL-20261227-UNBLOCK-MANUAL-UNBLOCK`、`Reviewer: Codex`）。實際退出碼與輸出附於 `handoff` 摘要與 PR 說明。

## 母卡解除阻塞條件與具體接回步驟

### 解除條件檢核

1. **現役派工器已載入 `#543`（`8817d0f51423e85b2d7dee305d22cb49b625bc70`）**：**已成立**
   - `.artifacts/releases/active` 指向 `orchestrator-8817d0f51423e85b2d7dee305d22cb49b625bc70`。
   - `.artifacts/orchestrator-release.json`、`supervisor.pid`（`1767416`）、唯一 `supervisor_runtime.py` 行程一致，`last_heartbeat_at` 持續推進至 `2026-12-26T20:38:24Z`。
   - `git merge-base --is-ancestor 8817d0f51423e85b2d7dee305d22cb49b625bc70 8817d0f51423e85b2d7dee305d22cb49b625bc70` 退出碼 `0`。
   - `~/.local/state/development-supervisor/runtime-release.json` 顯示 `included: true`、`heartbeat_advancing: true`。
2. **`CI-FAST-THEN-FULL-20261227-DEV`（PR #546）已合併至 `origin/dev`**：**尚未成立**
   - 最新候選 `6b2c1034a627d872965b1e86f1f52868f2f72986` 尚在 `in_progress`（run `52003627036` 的 `validate` 執行中），尚未完成複審、核准與合併。

> **整合處置警示**：`tools/development-orchestrator/bin/ai_status.py` 的 `unblock_parent_resolution_fields`（第 1276–1278 行）在 unblock helper 合併且未指定 `PARENT_STATUS`／`resolved_parent_status` 時，預設會將母卡狀態改為 `todo`。因條件 2 尚未成立，**整合本解阻卡時必須明確保留母卡為 `blocked`（`PARENT_STATUS=blocked`、`PARENT_WAITING_FOR=Claude`）**，待 PR #546 合併至 `origin/dev` 並轉 `done` 後，才由 Supervisor 恢復母卡為 `in_progress`／`todo`。

### 條件 2 成立後給母卡 owner `Antigravity` 的具體接回步驟

1. 在 `antigravity/ci-fast-then-full-20261227` 工作樹從包含 PR #546（`scripts/ci_select_tests.py`、`tests/ci/test_ci_select_tests.py`）的最新 `origin/dev` 正常同步（未發布前才可 rebase，已發布分支採 `git merge origin/dev`）。
2. 先留存現役派工器 PID `1767416`（`orchestrator-8817d0f51423e85b2d7dee305d22cb49b625bc70`）唯讀核對紀錄，以及修改前 `.github/workflows/repository-validation.yml` 與 `.github/workflows/workbench-browser.yml` 的全部工作與測試數對照表。
3. 串接已合併的 `scripts/ci_select_tests.py`（`--base`/`--head`/`--run`），更新兩份 workflow 與 `AI_COLLABORATION_GUIDE.md`：
   - PR 更新只跑快速檢查（文件／格式／語法／敏感資訊／受影響單元測試），未知影響範圍擴大測試，不得回報零測試通過。
   - 完整檢查維持既有全部工作與測試，由核准後派工器加上 `ci-full` 標籤觸發一次；保留手動觸發供高風險改動先跑。
   - 快速與完整檢查使用不同工作名稱，不需要的完整工作不以 skipped 冒充通過。
   - 保留 `dev`/`main` 每次 push、部署與收證執行不減少不取消；同 PR 新版本取消舊版本快速與完整檢查。
4. 補隔離測試證明「只過快速檢查不會被合併」，記錄修改前後執行分鐘數、切換後既有 PR 處理方式與還原步驟。
5. 以母卡 PR 實測完整路徑：快速檢查通過 → 交 `Claude` 獨立審查核准 → 派工器觸發單次同 SHA 完整檢查 → 全數 `SUCCESS` 後合併。
