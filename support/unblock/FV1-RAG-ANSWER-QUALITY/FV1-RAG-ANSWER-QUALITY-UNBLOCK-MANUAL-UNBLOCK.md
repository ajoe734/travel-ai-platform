# FV1-RAG-ANSWER-QUALITY 解阻診斷紀錄

## 結論

父卡 `FV1-RAG-ANSWER-QUALITY` 的相依 `VOICE-E2E-TRAVEL-01-DEV-59`
已是 `done`（PR #516、merge `29c31f5e4da2ae1ee18c871fd405d738ac15eb76`），但候選
`7c5bf8590bc5b633e1a43f05fc7840474998dd50`（PR #582）仍不能恢復審查：其 PR
合併結果的 `validate` 唯一失敗，已在最新 `origin/dev`
`7c4303f98e0927f2c5c78de315c23c4196b2bc0a` 以同一組三例重現。這是
`tests/ci/test_ci_select_tests.py` 的既有選案預期失敗，與父卡 16 個
`write_scopes` 檔案無關。

修正此失敗的 PR #577（`cbc8df52eb41785f06ee67d365f33d63f294a23d`）仍為
`OPEN`，尚未合併進 `origin/dev`。本解阻卡不得跨卡修改其
`.github/workflows/**` 或 `tests/ci/**` 範圍，也不能把既有失敗誤報為父卡候選通過。

## 唯讀定位

`2026-12-28` 的 `ai-status.sh show` 與 GitHub 核對如下：

| 項目 | 觀察 | 證據 |
| --- | --- | --- |
| 相依狀態 | `VOICE-E2E-TRAVEL-01-DEV-59` 為 `done` | `ai-status.sh show VOICE-E2E-TRAVEL-01-DEV-59` |
| 父卡／候選 | `FV1-RAG-ANSWER-QUALITY` 為 `blocked`，PR #582 head 為 `7c5bf8590bc5b633e1a43f05fc7840474998dd50` | `ai-status.sh show FV1-RAG-ANSWER-QUALITY`、`gh pr view 582` |
| 失敗範圍 | PR #582 的 Repository validation run `52140417406`，僅 `validate` failure；`db-migration-lifecycle`、`db-repository-tests`、`workbench-browser`、`workbench-api-browser` 均 SUCCESS | PR #582 的 `statusCheckRollup`；父卡 machine-truth `next` |
| 最小重現 | 在 `origin/dev` `7c4303f9` 執行同一參數化案例，3 failed、3 passed；失敗為 `services/billing/export.py`、`tools/development-orchestrator/common.py`、`AGENTS.md` 三個 input 都錯誤選入 `tests/voice_evidence_test.py` | `python3 -m pytest tests/ci/test_ci_select_tests.py::test_selection_on_the_current_repository -q`，exit `1` |
| 修正未入幹 | PR #577 head `cbc8df52eb41785f06ee67d365f33d63f294a23d` 對 `7c4303f9` 是 descendant，且 diff 涵蓋 `.github/workflows/repository-validation.yml`、`.github/workflows/workbench-browser.yml`、`tests/ci/test_ci_select_tests.py`；PR 仍 `OPEN` | `git merge-base --is-ancestor 7c4303f9 cbc8df52` exit `0`、`git diff --stat 7c4303f9...cbc8df52`、`gh pr view 577` |

本機重現只檢驗 CI 阻塞成因，未修改產品碼、題組、量測器或任何父卡範圍檔案；也沒有啟動服務、瀏覽器或資料庫。

## 父卡具體接回步驟

1. 先由 PR #577 的既有 owner/reviewer 完成候選 lifecycle 並合併，確認修正已在
   `origin/dev`；本解阻卡不重做其 CI 選案實作。
2. 父卡 owner `Antigravity` 保留已發布的候選歷史，不 rebase/amend/force-push；在其
   worktree 對最新 `origin/dev` 使用正常 `git merge origin/dev`，重新驗證並推送新 SHA。
3. 對新的 PR #582 head 重新交審給 `Codex2`；舊的失敗 CI 與交審不沿用。快速檢查通過後，
   由既有 candidate lifecycle 進行異家獨立審查與同 SHA 完整 CI。

在步驟 1 前，父卡應維持 `blocked`，`waiting_for` 應指向 PR #577 的完成／合併，而不是
聲稱 DEV-59 或產品候選尚未就緒。`ai-status.sh` 禁止 dispatched worker 修改其他任務，
因此本卡以此文件及自身 handoff 提供可由 Supervisor 寫入父卡的具體 next；不跨卡寫入 machine truth。

## 驗收與證據對照（AI Collaboration Guide §0.7）

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| Diagnose why the dependency-ready parent remains blocked | `tests/ci/test_ci_select_tests.py::test_selection_on_the_current_repository`；PR #582、#577 machine state | `origin/dev` 現況重現 3 failed／3 passed；PR #577 合併後的修正版未在本分支重放，因其不屬本卡 write scope 且仍 OPEN | 上節最小重現命令 exit `1`；`gh pr view 582`、`gh pr view 577`、`ai-status.sh show` 均唯讀成功 | 尚待 PR #577 合併及父卡同步後的新 candidate CI |
| Make only the task-scoped change needed to unblock or document the remaining blocker | 僅本文件 | 新增可追溯診斷、不可跨卡的邊界與 3 步接回條件 | 提交後執行 `git diff --check`、`python3 scripts/validate_repository.py` 與秘密檢查 | 不修改父卡、PR #577 或產品程式 |
| Produce task-scoped commit/push/PR evidence for any canonical change | 本分支與本文件 | 待本提交推送、建立 PR、核對 PR head 後以 exact SHA handoff | 本文件後續 commit／PR evidence | hosted CI 與 reviewer approval 為 handoff 後 pending |
| Update the parent task with the concrete unblocked next step | 上節「父卡具體接回步驟」 | 因單任務寫入保護不直接改父卡；提供 Supervisor 可落盤的 next | `ai-status.sh progress FV1-RAG-ANSWER-QUALITY ...` 已明確拒絕：`Dispatched worker cannot mutate a different task` | Supervisor 須在 PR #577 合併後，將父卡恢復為 `in_progress` 並採用上列步驟 2–3 |
