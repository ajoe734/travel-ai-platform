# FV1-UI-MERCHANT-DEV-3 解阻診斷紀錄

## 結論

父卡 `FV1-UI-MERCHANT-DEV-3` 並非缺少程式修正或相依卡；其已鎖定、已審核的
候選 `b91274f9ed8e40af7863415cfe51e9a0119b4a28`（[PR #575](https://github.com/ajoe734/travel-ai-platform/pull/575)）被共同的 CI 選案基線阻擋。

- PR #575 的 `db-migration-lifecycle`、`db-repository-tests`、`workbench-browser` 與
  `workbench-api-browser` 都是 `SUCCESS`。唯一失敗的是 `validate`（run
  `52145621802`），失敗內容為 `origin/dev` `7c4303f9` 的三項 `ci_select_tests`
  映射基線問題，而非本候選的排程授權修正。
- 基線修復已在 [PR #577](https://github.com/ajoe734/travel-ai-platform/pull/577) 的
  `a0077f0ef7e720a18dd36047f820ef48e8541c3a` 完成；其同一 PR head 的 `validate`、
  `db-migration-lifecycle`、`db-repository-tests`、`workbench-browser` 與
  `workbench-api-browser` 皆為 `SUCCESS`（runs `52162989493`、`52162989438`），且
  GitHub 顯示 `OPEN` / `CLEAN`。但該卡仍保有較早 `CANCELLED` run 的失敗機器狀態，
  尚未由 GitHub-bus recovery/reconcile 收錄並合併。

因此本卡不重送或改寫已審核的 `b91274f9`，也不跨卡修改 CI workflow／選案器。這會
違反鎖定候選與單卡寫入邊界，且不能排除已確認的共同基線根因。

## 父卡具體接回步驟

1. Supervisor／GitHub-bus 對 `CI-FAST-THEN-FULL-20261227` 的 PR #577 候選
   `a0077f0e` 執行 candidate-CI recovery/reconcile，僅採用同 SHA 的完整成功結果，
   排除舊 `CANCELLED` run；依既有 lifecycle 合併 PR #577 至 `dev`。
2. 合併後確認 `origin/dev` 含 `a0077f0e` 的修復，再對 PR #575 的同一個候選
   `b91274f9` 重新由 GitHub-bus 收錄／觸發所需 CI；不得修改其 branch 或 SHA。
3. 若該 SHA 的必要完整檢查皆成功，讓既有 review／CI lifecycle 繼續整合。若仍失敗，
   以該 run 的明確失敗輸出建立新的最小重現；不要把共用基線失敗歸為排程授權缺陷。

本解阻卡合併時，請保持父卡 `blocked`，並將其 `next` 更新為上述第 1 步；直到
PR #577 合併、再收錄 PR #575 的同 SHA 結果後，才將父卡恢復為可整合狀態。

## 驗收與證據對照（AI_COLLABORATION_GUIDE.md §0.7）

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| Diagnose why the dependency-ready parent remains blocked | 父卡 machine truth、PR #575/#577/#586 的 PR head 與 check rollup | 父卡 `ci_status=failure` → 確認失敗僅為共用選案基線；基線修復 exact-SHA 必要 checks 已成功但未收錄／合併 | `ai-status.sh show FV1-UI-MERCHANT-DEV-3`、`ai-status.sh show CI-FAST-THEN-FULL-20261227`、`gh pr view 575/577/586 --json ...`；皆 exit `0`，2026-12-28 | 未修改或重跑鎖定候選；recovery/reconcile 僅 Supervisor／GitHub-bus 可執行 |
| Make only the task-scoped change needed to unblock or document the remaining blocker | 僅本檔 | 不適用：補建 dispatch 指定但本 branch 原先缺少的 artifact，記錄不可由 owner 自行解除的 CI lifecycle 卡點 | `git diff --check`、`python3 scripts/validate_repository.py` 於提交前執行 | 不修改產品碼、workflow、父卡候選或其他卡的 CI 修復 |
| Produce task-scoped commit/push/PR evidence for any canonical change | 本 branch 與本檔 | 不適用；提交、普通推送與 PR head 一致性於下節記錄 | `git status --short --branch`、`git rev-parse HEAD`、`git ls-remote`、`gh pr view` | hosted CI／獨立審查待本卡候選交接後進行 |
| Update the parent task with the concrete unblocked next step | 父卡 `next` machine-truth update 與本節「父卡具體接回步驟」 | 從「等待 Codex2」→ 明確為 GitHub-bus 對 PR #577 recovery/reconcile 後才收錄 PR #575 同 SHA | `ai-status.sh progress FV1-UI-MERCHANT-DEV-3 ...`；本輪執行後以 task slice 覆核 | 不能以文件自動解除父卡；PR #577 合併是外部 lifecycle 條件 |

## 範圍與未執行項

這是純診斷／交接文件變更。未啟動服務、Docker、瀏覽器、Playwright、資料庫或真實
供應商操作；沒有把這些未執行項標示為通過。
