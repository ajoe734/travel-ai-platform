# FV1-REUSE 解阻紀錄

2026-12-18，Codex 查核 [PR #24](https://github.com/ajoe734/travel-ai-platform/pull/24)（open，base dev）。父卡沒有前置相依。卡點是發布後新增提交超出範圍，且原審查已失效。本卡只交付定位及復原驗證，未修改父分支、共用 CI 或授權。

## 提交歸屬與處置

- `ai-status.sh show FV1-REUSE` 的 candidate、reviewed、ci SHA 及本機父分支均為 A = `ff117ffffc38f431fe1b0b7f8daa52b173d81a2b`。Antigravity2 的核准只涵蓋 A。
- 遠端父分支和 PR head 均為 B = `5212b3728296a516634e14ceba3a246f75242afb`，B 的唯一父提交是 A。B 的 trailer 為 OSS-02、Reviewer pending。狀態工具查無獨立 OSS-02 卡。依 docs/collaboration/backlog.md 和父卡摘要，OSS-02 屬父卡工作包，不能據此擴大 write_scopes。[push](https://github.com/ajoe734/travel-ai-platform/actions/runs/49799119076) 與 [另一筆檢查](https://github.com/ajoe734/travel-ai-platform/actions/runs/49799129844) 均回報 B success，未取得 B 的核准。
- B 增加 PR 範本三欄及 validate 的盤點步驟，兩者都在範圍外。A 的 docs/adr/0006-full-v1-dependency-selection.md 已有「OSS-02 功能 PR 檢核（可複製）」。建議父卡保留 B 的四項 CLI 測試，以後續提交撤掉兩個共用檔的增量，同步移除 docs/verification/oss/FV1-REUSE.md 對該接線的描述並補實測。無需擴權。

## 父卡接續順序

Codex 在父卡 worktree 重新 fetch 並核對 PR head、審查和 CI。仍為 A → B 且無新鎖定候選時，先以 `git merge --ff-only origin/codex/fv1-reuse` 接上 B。若有分歧或新提交，保留雙方 refs 重新核對。僅在 B 上執行下列反向補丁，確認範圍後以 FV1-REUSE 提交。不得覆寫發布歷史。

```sh
git diff 5212b372^ 5212b372 -- .github/pull_request_template.md .github/workflows/repository-validation.yml docs/verification/oss/FV1-REUSE.md | git apply -R --index
git diff --cached --name-only ff117ff
```

再合併最新 origin/dev 重現下列盤點問題。於 scripts/full_v1_inventory.py 依追蹤檔與匯入位置辨認本地模組，在 tests/full_v1/inventory/ 補同目錄、repo 套件與未知第三方拒絕案例，避免全域略過同名套件。核對清冊與驗證文件，重跑 CLI、單測及 repository 檢查，確認 PR 淨差異在父卡五個授權路徑內。普通 push 後以新 SHA 重交 Antigravity2 及 CI。

## 驗收證據

基線 D = `e0e08aad57660b71079ff2a78422fb9afecdaccd`。Git 2.43.0、Python 3.12.3。以下只在獨立 index 與暫存目錄模擬。

| 項目 | 依據與位置 | 原狀與模擬結果 | 命令及退出碼 | 限制 |
|---|---|---|---|---|
| 範圍與最小修復 | B 的四檔增量 | 反向套用上述三檔後相對 A 只剩 tests/full_v1/inventory/test_inventory.py | git read-tree B、上述補丁改用 --cached、git diff --cached --exit-code A -- .github docs 均 0 | 父卡尚未提交 |
| 保留 dev 變更 | D 的 workflow 已另有修改 | 合併模擬後再反套三檔，tree 282fd71b188a1c993c76f3e0392fd81ab076019a 的 .github 與 D 相同 | git merge-tree --write-tree D B、讀入所得 tree、反套、git diff --cached --exit-code D -- .github 均 0 | 未實際合併 |
| 盤點與回歸 | external_imports → main 的固定排除集合漏掉本地匯入。tests/full_v1/contracts/test_shared.py 引用 specs/full_v1/shared/validation.py，tests/full_v1_interaction/test_accessibility_assertions.py 引用同目錄 accessibility_assertions.py | B 的 CLI 0，模擬 tree 的 CLI 1，列出 specs、accessibility_assertions 等。兩版單測均 7 項通過，無法涵蓋此整合問題 | 各 tree 用 git checkout-index --all 匯出，git init 後 git add -f db services connectors scripts tests，再跑 python3 scripts/full_v1_inventory.py 及 python3 -m unittest discover -s tests/full_v1/inventory（單測均 0） | 父卡待修，未斷言所有未知項均為本地 |
| 本卡交付與接續 | 本檔及父卡 next | 文件靜態檢查通過，父卡由原 owner 接續上述步驟 | python3 scripts/validate_repository.py、git diff --cached --check 均 0。提交、遠端與 PR head 以本卡 handoff 為準 | 文件變更未跑 DB、瀏覽器、真實供應商或部署，候選 CI 另收錄 |
