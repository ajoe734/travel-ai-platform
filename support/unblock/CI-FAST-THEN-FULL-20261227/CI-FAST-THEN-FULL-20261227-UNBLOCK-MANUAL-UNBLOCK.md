# CI-FAST-THEN-FULL-20261227 解阻診斷紀錄

## 摘要結論

- 父卡 `CI-FAST-THEN-FULL-20261227` 的兩項前置依賴（`CI-DEDUPE-PUSH-PR-20261227`、`CI-FULL-GATE-DISPATCHER-20261227`）均已 `done` 且合併至 `origin/dev`，但父卡仍有**兩項未解除卡點**，目前**不得**解除阻塞、交審或合併快速檢查切換：
  1. **卡點 1（硬前提，尚未完成）**：現役派工器 PID `1462802` 與 `.artifacts/releases/active` 仍指向 `orchestrator-42bd8fa57851d659fcc24d19dc97ac23fbaa36c7`，尚未載入 `CI-FULL-GATE-DISPATCHER-20261227`（PR #543）的合併提交 `8817d0f51423e85b2d7dee305d22cb49b625bc70`。主機 `dev-supervisor` 已嘗試自動換版並於重啟前偵測到 `worker changed during activation` 而安全回滾，目前正再次進入 `waiting_idle` 停派等待切換。
  2. **卡點 2（重疊範圍子開發卡仍在退修）**：`CI-FAST-THEN-FULL-20261227-DEV`（PR #546，owner `Claude`，reviewer `Codex`）的 `write_scopes`（`scripts/ci_select_tests.py`、`tests/ci/test_ci_select_tests.py`）與母卡 `write_scopes`（`scripts/`、`tests/ci/`）重疊；候選 `b28b9c77d1040dd66410185eef3dd726d0be241b` 已於 `2026-12-26T19:45:26Z` 遭 `Codex` 退修三項可重現的測試選案漏選，目前為 `in_progress` 由 `Claude` 修正中。
- 本解阻任務基線已快轉同步至 `origin/dev` `8f7fbffade90bc0c053c2eb570c1b0ef26b586ca`（唯讀核對時間：`2026-12-26T19:49:39Z`）。本輪僅新增本紀錄，未切換 `.artifacts/releases/active`、未重啟 PID `1462802`、未修改產品碼／workflow／指南，亦未跨卡改寫父卡 `CI-FAST-THEN-FULL-20261227`。
- **本卡自身推送限制**：`Antigravity2` 執行環境位於隔離 `HOME=/home/hsinping_hung_cctech_support_com/.gemini-agy2`，缺少 Git credential helper、SSH key 與 `gh` 登入，無法執行非互動 `git push` 或建立 PR。本輪依規則不繞過認證邊界、不送出未推送分支的 `handoff`，改為完成本地任務範圍提交與靜態驗證後以 `blocker` 落盤，交具推送能力之 lane（或改派／維運）普通推送並開 PR 交 `Codex` 獨立審查。

## 卡點 1：現役派工器尚未載入 PR #543（自動換版回滾根因）

### 依賴與版本核對

| 項目 | 狀態／值 | 核對依據 |
| --- | --- | --- |
| `CI-DEDUPE-PUSH-PR-20261227` | `done`（PR #542，head `d3e61b11fa0f314b1913fe12ede25066a0b6f3a5`，merge `42bd8fa57851d659fcc24d19dc97ac23fbaa36c7`） | `ai-status.sh show CI-DEDUPE-PUSH-PR-20261227` |
| `CI-FULL-GATE-DISPATCHER-20261227` | `done`（PR #543，head `d8837a7f67971a7239125fc72e20173d791cd05d`，merge `8817d0f51423e85b2d7dee305d22cb49b625bc70`，合併於 `2026-12-26T19:17:19Z`） | `ai-status.sh show CI-FULL-GATE-DISPATCHER-20261227` |
| `.artifacts/releases/active` | `orchestrator-42bd8fa57851d659fcc24d19dc97ac23fbaa36c7` | `readlink -f .artifacts/releases/active` |
| `.artifacts/orchestrator-release.json` | `active`: `orchestrator-42bd8fa57851d659fcc24d19dc97ac23fbaa36c7`（`activated_at`: `2026-12-26T19:41:19.085488+00:00`）；`previous[0]`: `orchestrator-8817d0f51423e85b2d7dee305d22cb49b625bc70` | 唯讀讀取 `.artifacts/orchestrator-release.json` |
| 執行中行程 | PID `1462802`（由 `hc-hold-fd9ed9db.service` 持有）仍執行 `orchestrator-42bd8fa57851d659fcc24d19dc97ac23fbaa36c7/tools/development-orchestrator/control_plane/runtime/supervisor_runtime.py` | `ps -ef` 唯讀核對 |
| 祖先關係檢查 | `git merge-base --is-ancestor 8817d0f51423e85b2d7dee305d22cb49b625bc70 42bd8fa57851d659fcc24d19dc97ac23fbaa36c7` → rc `1`（未包含）；`git merge-base --is-ancestor 8817d0f51423e85b2d7dee305d22cb49b625bc70 origin/dev` → rc `0`（已於 `origin/dev`） | canonical repo 唯讀檢查 |

### 自動換版回滾與再排隊時間軸

依據 `.artifacts/.orchestrator/release-lifecycle.jsonl`、主機 `~/.local/state/development-supervisor/history.jsonl` 與 `~/.local/state/development-supervisor/runtime-release.json` 唯讀查證：

1. `ts=1798313369`：`dev-supervisor` 首次提交 `#543` 換版請求，暫停各 lane 新派工 600 秒（`stage: "waiting_idle"`），保留在途工作。
2. `ts=1798313861`／`2026-12-26T19:40:47.697397+00:00`：建立 `.artifacts/releases/orchestrator-8817d0f51423e85b2d7dee305d22cb49b625bc70` 並通過 `release-lifecycle.py activate` 全套測試驗證（`verified: true`），`active` 指標切至 `orchestrator-8817d0f51423e85b2d7dee305d22cb49b625bc70`。
3. 同輪於 `runtime_release.py:activate()` 重啟前檢查遇到 `activation_error: "worker changed during activation"`，未中斷 PID `1462802`，並於 `2026-12-26T19:41:19.086022+00:00` 自動回滾 `active` 至 `orchestrator-42bd8fa57851d659fcc24d19dc97ac23fbaa36c7`（`verified: true`）。
4. `2026-12-26T19:49:39Z` 覆核時 `~/.local/state/development-supervisor/runtime-release.json` 仍為 `loaded: "42bd8fa57851d659fcc24d19dc97ac23fbaa36c7"`、`target: "8817d0f51423e85b2d7dee305d22cb49b625bc70"`、`included: false`、`can_request: true`、`approval_pending: true`，且已有新的 `pending`（`stage: "waiting_idle"`，停派至 unix timestamp `1798315142.75`，等待在途工作結束）。`interrupts` 名單包含本 worker（`antigravity2-20261226T194447Z-c0194d4b`）以及 `VOICE-E2E-TRAVEL-01-DEV-71`、`FV1-RAG-ANSWER-QUALITY`、`codex-20261226T194611Z-238c0e19`；本 worker 結束退場可減少下一輪換版變動干擾，實際換版與重啟仍須由原生 `dev-supervisor` 或維運人員在受控視窗完成。

Worker 依規定**不得**自行切換 `.artifacts/releases/active`、呼叫 `release-lifecycle.py activate` 或重啟 PID `1462802`。

## 卡點 2：重疊範圍之子開發卡 `CI-FAST-THEN-FULL-20261227-DEV` 仍在退修實作

- 任務：`CI-FAST-THEN-FULL-20261227-DEV`（owner `Claude`，reviewer `Codex`，[PR #546](https://github.com/ajoe734/travel-ai-platform/pull/546)）
- 範圍重疊：`write_scopes` 為 `scripts/ci_select_tests.py` 與 `tests/ci/test_ci_select_tests.py`，與父卡 `CI-FAST-THEN-FULL-20261227` 的 `scripts/`、`tests/ci/` 重疊。
- 狀態（`2026-12-26T19:46:24Z`）：`in_progress`。原候選 `b28b9c77d1040dd66410185eef3dd726d0be241b`（hosted CI run `51994022399` 三項通過）於 `2026-12-26T19:45:26Z` 遭 `Codex` 首輪審查退修三項可重現的測試選案漏選，目前由 `Claude` 修正中：
  1. 根目錄及萬用樣式：`Path(".").rglob("*.md")` 與 `glob.glob("**/*.md", recursive=True)` 讀取檔案時未納入引用或標記 opaque。
  2. 多參數常數路徑：`Path("docs", "guide.md").read_text()` 未解析且在隔離區被靜默略過。
  3. 單段常數模組動態匯入：`importlib.import_module("helper")`（並需同測 `__import__`）未建邊且未標記 opaque。

在子開發卡完成修復、跨模型家族複審、同 SHA 完整 CI 並合併至 `origin/dev` 前，父卡不應平行改寫 `scripts/` 或 `tests/ci/`。

## 驗收與證據對照表（`AI_COLLABORATION_GUIDE.md` §0.7）

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| Diagnose why the dependency-ready parent remains blocked | `.artifacts/releases/active`、`.artifacts/orchestrator-release.json`、`.artifacts/.orchestrator/release-lifecycle.jsonl`、主機 `~/.local/state/development-supervisor/history.jsonl` 與 `runtime-release.json`、`ai-status.sh show`（母卡／依賴／子開發卡） | 不適用（診斷與文件紀錄）；已查明自動換版回滾根因（`worker changed during activation`）與 `#546` 退修三項漏選 | `ai-status.sh show`、`readlink -f`、`git merge-base --is-ancestor`、`ps -ef` 均已唯讀執行並核對（見上方兩節表格與時間軸）；核對時間 `2026-12-26T19:49:39Z`，基線 `origin/dev` `8f7fbffade90bc0c053c2eb570c1b0ef26b586ca` | 未取得 `journalctl --user -u dev-supervisor.service` 系統日誌（權限限制）；已由 `history.jsonl`、`release-lifecycle.jsonl` 與 `runtime-release.json` 交叉佐證 |
| Make only the task-scoped change needed to unblock or document the remaining blocker | 僅新增 `support/unblock/CI-FAST-THEN-FULL-20261227/CI-FAST-THEN-FULL-20261227-UNBLOCK-MANUAL-UNBLOCK.md` | 不適用（純文件變更，無產品或控制面程式異動） | 靜態驗證 `git diff --check`、`python3 scripts/validate_repository.py`（12 原檔、1612 連結、5 JS）、`python3 scripts/check_secret_hygiene.py` 皆 exit `0`（詳見下方「靜態驗證紀錄」） | 依界線未切換現役 release、未重啟 PID `1462802`、未改動 workflow 或產品碼；不代表派工器已換版 |
| Produce task-scoped commit/push/PR evidence for any canonical change | `antigravity2/ci-fast-then-full-20261227-unblock-manual-unblock` 分支單檔本地提交 | 隔離 `HOME` 無 GitHub 認證無法推送／開 PR；已改為本地提交 + `blocker` 落盤 | `GIT_TERMINAL_PROMPT=0 git push --dry-run origin HEAD:refs/heads/antigravity2/ci-fast-then-full-20261227-unblock-manual-unblock` 退出碼 `128`（`fatal: could not read Username for 'https://github.com': terminal prompts disabled`）；完整本地 SHA 見 `ai-status.sh show CI-FAST-THEN-FULL-20261227-UNBLOCK-MANUAL-UNBLOCK` | 尚無遠端分支、PR 與 hosted CI；須由具推送能力之 lane 原樣普通推送並開 PR 交 `Codex` 獨審 |
| Update the parent task with the concrete unblocked next step | 派工限制禁止跨卡寫入父卡 `CI-FAST-THEN-FULL-20261227`；解除條件與具體下一步記錄於本檔下節 | 不適用（遵循單任務寫入保護，不繞過 dispatch guard） | 參見下節「父卡解除阻塞條件與具體下一步」；後續由 Supervisor 依兩項條件成立狀態恢復父卡 | 本卡完成前／雙條件未同時成立前，父卡維持 `blocked`（不得以 `PARENT_STATUS=todo` 提前解除） |

## 靜態驗證紀錄

本文件產出後於工作樹執行以下檢查（結果為本次提交前實測，純文件靜態驗證；未執行產品 pytest、PostgreSQL、瀏覽器、真實供應商或 hosted CI）：

- `git diff --check`：exit `0`（無空白／衝突標記問題；提交前另以 `git diff --cached --check` 覆核新增檔）
- `python3 scripts/validate_repository.py`：exit `0`（`Repository checks: passed`，12 原檔、1612 連結、5 JavaScript scripts）
- `python3 scripts/check_secret_hygiene.py`：exit `0`（`secret hygiene passed`）

## 父卡解除阻塞條件與具體下一步

### 必須同時成立的兩項解除條件

在下列兩項條件**同時成立**前，請 Supervisor 維持 `CI-FAST-THEN-FULL-20261227` 為 `blocked`（若本解阻卡在條件未滿時先整合，請以 `PARENT_STATUS=blocked` 保留父卡阻擋狀態）：

1. **現役派工器已載入 `#543`（`8817d0f51423e85b2d7dee305d22cb49b625bc70`）**：
   - `readlink -f .artifacts/releases/active` 指向含 `8817d0f51423e85b2d7dee305d22cb49b625bc70` 之 release。
   - `.artifacts/orchestrator-release.json` 的 `active` 與新執行中 `supervisor_runtime.py` PID 載入版本一致且心跳推進。
   - `git merge-base --is-ancestor 8817d0f51423e85b2d7dee305d22cb49b625bc70 <active_sha>` 退出碼為 `0`。
   - `~/.local/state/development-supervisor/runtime-release.json` 顯示 `included: true`。
2. **`CI-FAST-THEN-FULL-20261227-DEV`（PR #546）已合併至 `origin/dev`**：
   - 三項漏選修復完成並通過 `Codex` 獨立複審與同 SHA 完整 CI，狀態為 `done` 且 `scripts/ci_select_tests.py`、`tests/ci/test_ci_select_tests.py` 已落入 `origin/dev`。

### 雙條件成立後給 `Antigravity` 的具體下一步

1. 在 `antigravity/ci-fast-then-full-20261227` 工作樹從最新 `origin/dev` 正常同步（未發布前才可 rebase，已發布分支採 `git merge origin/dev`）。
2. 先留存現役派工器唯讀核對紀錄，以及修改前 `repository-validation.yml` 與 `workbench-browser.yml` 的全部工作與測試數對照表。
3. 串接已合併的 `scripts/ci_select_tests.py`（`--base`/`--head`/`--run`），更新兩份 workflow 與 `AI_COLLABORATION_GUIDE.md`：
   - PR 更新只跑快速檢查（文件／格式／語法／敏感資訊／受影響單元測試），未知影響範圍擴大測試，不得回報零測試通過。
   - 完整檢查維持既有全部工作與測試，由核准後派工器加上 `ci-full` 標籤觸發一次；保留手動觸發供高風險改動先跑。
   - 快速與完整檢查使用不同工作名稱，不需要的完整工作不以 skipped 冒充通過。
   - 保留 `dev`/`main` 每次 push、部署與收證執行不減少不取消；同 PR 新版本取消舊版本快速與完整檢查。
4. 補隔離測試證明「只過快速檢查不會被合併」，記錄修改前後執行分鐘數、切換後既有 PR 處理方式與還原步驟。
5. 以本卡 PR 實測完整路徑：快速檢查通過 → 交 `Claude` 獨立審查核准 → 派工器觸發單次同 SHA 完整檢查 → 全數 `SUCCESS` 後合併。

## 本卡交付與推送交接說明

因 `Antigravity2` 隔離 `HOME` 無 Git credential helper 與 `gh` 認證，請具推送能力之 lane（或維運人員）核對本地分支 `antigravity2/ci-fast-then-full-20261227-unblock-manual-unblock` 之單檔提交（SHA 見 `ai-status.sh show CI-FAST-THEN-FULL-20261227-UNBLOCK-MANUAL-UNBLOCK`），執行普通 non-force 推送並對 `dev` 建立 PR 交 `Codex` 獨立審查。本卡無需重做診斷內容，亦不得複製或變更其他 lane 的憑證。
