# FV1-INTERACTION-TIMELINE-DEV 解阻規劃決議

日期：2026-12-21。此文件只處理 `FV1-INTERACTION-TIMELINE-DEV` 的共用 CI
回歸接回方法；不改寫該卡已鎖定的投影候選，也不建立另一個
`timeline_projection` 或冪等修復。

## 決議

沒有待裁決的產品或契約選項。既有的唯讀投影契約仍以 UCV-10、
`specs/full_v1/shared/conversation-event.schema.json`、既有驗證入口及 ADR 0001–0003
為準：事件只從已驗證資料重建，缺少可信可見性、保存、送達或接通證據時不得推定
權限或成功。

`FV1-INTERACTION-TIMELINE-DEV` 的候選
`7bd47c72217068055d4b317ec9482765ed6315e3`（PR [#338](https://github.com/ajoe734/travel-ai-platform/pull/338)）
已由 Codex 以相同 SHA 審查，且只涵蓋：

- `services/conversations/timeline_projection.py`
- `tests/full_v1/workbench/test_timeline_projection.py`

它的兩次 `validate` 失敗不是投影契約 finding。失敗於共用的
`tests/full_v1/voice/gateway_contract/`：`connectors/voice_gateway/boundary.py:1671`
在重用操作時得到 `OperationConflictError: RECEIPT_MISSING`。PR #338 的
`db-migration-lifecycle` 與 `db-repository-tests` 已成功；同一失敗 job 也顯示
10 項 `test_timeline_projection.py` 都通過。

這是 #293（`1dbf643`）改變 `IdempotencyStore.update_result` 預設行為的共享回歸，
不在本卡 write scope 內。因此本卡採用的範圍切割是：

1. 不在 #338 補寫或重送 idempotency 修復，亦不為綠燈放寬語音收據或投影斷言。
2. 採用 PR [#346](https://github.com/ajoe734/travel-ai-platform/pull/346) 的最小共用修復，
   已於 `e6bb498621d2ebe87a4a95e8faa2c897306bafa0` 合入 `dev`。它恢復
   `IdempotencyStore.update_result` 對既有 `external_reference` 的預設保留；
   `ControlledProviderAdapter` 僅在需要供應商權威識別升級時顯式 opt-in。
3. #346 的同版 hosted `validate`、`db-migration-lifecycle` 及
   `db-repository-tests` 均為 SUCCESS。這只解除 #338 的共用回歸來源，不取代
   #338 新 SHA 的審查、CI 或任何外部驗收。

## 母卡接回條件

`FV1-INTERACTION-TIMELINE-DEV` 目前仍為 `blocked`，owner 為 Antigravity，
等待者為 Codex2。解阻 helper 合入後，母卡應恢復為 `todo`，交回原 owner，不保留
等待者。下一步必須在原分支執行，且因 `7bd47c7` 已發布／已審，禁止 rebase、amend
或 force-push：

1. `git fetch origin`，確認 `origin/dev` 含 `e6bb498`，並在
   `antigravity/fv1-interaction-timeline-dev` 普通 `git merge origin/dev`。若發生衝突，
   保留兩端歷史並依原卡 write scopes 處理；沒有衝突時不修改投影設計。
2. 對新的合併 SHA 重跑原 10 項 projection 回歸及
   `tests/full_v1/voice/gateway_contract/`，再跑 `python3 scripts/validate_repository.py`、
   `python3 scripts/check_secret_hygiene.py` 與 `git diff --check origin/dev...HEAD`。
   將退出碼、測試數與首個失敗（若有）記回原卡證據。
3. 普通 push 到 PR #338，以新 `CANDIDATE_SHA` 重新交 Codex 獨審；同一 SHA 必須重新
   通過 `validate`、`db-migration-lifecycle` 和 `db-repository-tests`，不能沿用
   `7bd47c7` 的審查或 CI。

## 保留的後續驗收

本決議不宣稱 DB、HTTP、client、瀏覽器、真人工作台、實機語音、真實供應商或上線
驗收已完成。那些仍由母卡 `FV1-INTERACTION-TIMELINE` 在開發卡成功整合後依原範圍
接續。本 helper 的文件驗證僅涵蓋本決議內容、引用與 repository 靜態檢查。

## 證據表（AI_COLLABORATION_GUIDE §0.7）

| Finding／驗收項 | 原始碼／狀態依據 | 舊版重現 → 決議後結果 | 命令、退出碼與證據 | 未驗項與限制 |
| --- | --- | --- | --- | --- |
| 找出 #338 紅燈的歸屬 | `7bd47c7` 的 write scopes 僅為投影與其測試；PR #338 validate jobs `156580384235`、`156580402855` | 24 筆 `voice/gateway_contract` `RECEIPT_MISSING`，但同 job 的 10 項 projection 通過 → 不將共用缺陷改寫入投影 | `gh pr view 338 --json ...`；`git diff --name-only origin/dev...7bd47c7`；`git diff --check origin/dev...7bd47c7`，均 exit 0 | 本 helper 不重跑產品碼；原卡重同步後必須重跑正式回歸 |
| 共用回歸已有可採用修復 | #346 merge `e6bb498`；`connectors/idempotency.py`、`connectors/providers/controlled.py` 與其回歸測試 | 原 #338 基線 `13ddc093` 仍缺 receipt → `origin/dev` 已含 #346 且 #346 的三個 hosted checks SUCCESS | `git log 7bd47c7..origin/dev` 顯示 `e6bb498`；`gh pr view 346 --json mergeCommit,statusCheckRollup`，exit 0 | #346 綠燈不是 #338 新候選的 CI |
| 母卡具體接回與候選一致 | canonical task slice：母卡 `blocked`、owner Antigravity、reviewer Codex、candidate/review SHA 同為 `7bd47c7` | 先前等待 #346 → 合併 `origin/dev` 後重候選、重審、重跑 CI | `ai-status.sh show FV1-INTERACTION-TIMELINE-DEV`；本文件「母卡接回條件」 | DB、HTTP、client、browser、實機、真實供應商與上線仍未驗 |
| 本解阻卡交付 | 本檔；不改產品程式 | 決議、scope cut、父卡 next 和驗收界線均已記錄 | 本卡執行 `python3 scripts/validate_repository.py` 與 `git diff --check`，結果隨候選 handoff 記錄 | 需 Codex 對本 helper 同 SHA 獨審及 hosted CI／merge lifecycle |
