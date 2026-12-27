# DEV-FIX-9ED733FCA047F00E 解阻診斷

日期：2026-12-28

## 結論與修正邊界

父卡 `DEV-FIX-9ED733FCA047F00E` 必須維持 `blocked`：它遇到實際 hosted CI
失敗，不是父卡候選欲修正的 cancelled-run reconciliation 缺陷。

- 父卡 PR [#586](https://github.com/ajoe734/travel-ai-platform/pull/586) 的 head 為 `eb121ea7cbfb4e90e7144ba6c989f677e37300cf`。
- [run 52171938542](https://github.com/ajoe734/travel-ai-platform/actions/runs/52171938542) 的 event 是 `pull_request`，故以下是 **PR 合併結果**，不是直接檢出 PR head 的結果。`validate` job `161328869595` 的 `Show event, checked-out SHA and PR head SHA` 顯示實際檢出 `de4de0102927c06ac48350549bb4ade6ec076beb`、PR head `eb121ea7…`。
- 該 job 執行 `python3 -m pytest tests --ignore=tests/db -v`，結果為 3 failed、8,620 passed；DB jobs 成功。
- `dev` direct-push [run 52115917462](https://github.com/ajoe734/travel-ai-platform/actions/runs/52115917462) 直接檢出 `7c4303f98e0927f2c5c78de315c23c4196b2bc0a`，也為 3 failed、8,620 passed，故問題已在父卡 base 存在。

`git diff --name-only 7c4303f9..eb121ea7` 僅列出
`tools/development-orchestrator/github_bus.py` 與
`tools/development-orchestrator/test_github_bus.py`，未含
`scripts/ci_select_tests.py` 或 `tests/ci/test_ci_select_tests.py`。本 task 因此只保存
可稽核診斷；不改 selector、不改寫父卡歷史，也不手動覆蓋 PR #586 的 failure。

## 真正 failure、本機 ERROR 與最小定位

hosted 的三個 failure 都是
`test_selection_on_the_current_repository` 對 `services/billing/export.py`、
`tools/development-orchestrator/common.py`、`AGENTS.md` 錯誤要求排除
`tests/voice_evidence_test.py`。

在 `7c4303f9` 以本機 `/usr/bin/python3` 執行
`python3 -m pytest tests/ci/test_ci_select_tests.py -q`，結果為 **3 failed、633 passed、2 errors**。
三個 failed 是上述 selector assertion；兩個 ERROR 是
`test_candidates_match_the_current_collection` 與
`test_static_references_cover_what_the_current_collection_used` 的 setup。它們因本機缺
CI `.venv` 套件，collection fixture 報 94 個 collection errors；它們不是 hosted
failure 或有效的動態重現。在 run 52171938542／52115917462 中兩項均通過。

以下可重跑 probe 直接呼叫正式 `Repository`／`select`，退出碼 0；三個路徑每次均
選入 `tests/voice_evidence_test.py`，理由均為
`services/application/__main__.py:197 檔案位置的來源太複雜，追蹤不完`：

```bash
python3 -c 'import json; from scripts import ci_select_tests as ci; repo=ci.Repository(ci.ROOT); changed=["services/billing/export.py", "tools/development-orchestrator/common.py", "AGENTS.md"]; rows=[]
for path in changed:
 full, selected=ci.select(repo,[ci.Change("M",path,"100644")]); reasons=selected["tests/voice_evidence_test.py"]; rows.append((path, full, reasons))
assert all(not full for _, full, _ in rows); assert all(any("services/application/__main__.py:197 檔案位置的來源太複雜，追蹤不完" in reason for reason in reasons) for _, _, reasons in rows); print(json.dumps(rows, ensure_ascii=False))'
```

匯入鏈是：`tests/voice_evidence_test.py -> services/application/offers.py -> services/application/http.py -> services/application/booking.py -> services/application/__main__.py`。

相鄰候選依序為 `129ecd47aafc370073ec008f55d40f563bca1c10` →
`b3561a75079de3dac612830445723af46017bed7` →
`d726cb7245154bc28564a90c9ef38c70f79725b9` →
`16da3c4eaff56c884eebf0b12679e79aaa13d444` → 本次修訂候選，均保留在同一支
PR #589。`129ecd47` 缺完整驗收對照；`b3561a75` 的 probe 錯把 `selected` 當
tuple 序列；`d726cb72` 已將 probe 修正為以正式的 `dict[str, list[str]]` 回傳型別
直接索引並掃描理由清單，且獲核准。`16da3c4e` 則新增現役
`github_bus.py` 辨識前置的定位。本次只補齊這些相鄰候選與 hosted 證據的歸屬，
不把 probe 修正錯歸為本次變更。本次已原樣實跑該命令並讀取標準輸出；輸出含三個
變更路徑各自的空 `full` 理由與
`每次都選：services/application/__main__.py:197 檔案位置的來源太複雜，追蹤不完`，退出碼為 0。

## 接回路徑

不要重開 selector 卡或交給已於 2026-12-27 13:32:48Z 完成的
`CI-FAST-THEN-FULL-20261227-DEV`／PR #546。現役
`CI-FAST-THEN-FULL-20261227`（owner `Codex2`、reviewer `Antigravity`、PR
[#577](https://github.com/ajoe734/travel-ai-platform/pull/577)）已直接更新三個 assertion；
唯讀查詢時其 head 是 `11f658f5ab7199160a06b674466d1193c5d5d18f`。根因是 PR #572
`f1ac4169` 變更 `services/application/__main__.py` 後，PR #546 沿用舊綠燈基線。

先等待 PR #577 合併 `dev`，再讓父卡候選走新的 review/CI lifecycle；此前不得
override #586。整合本 helper 時，`transition_after_merge` 經由
`unblock_parent_resolution_fields` 預設會把父卡設為 `todo`；整合者必須顯式傳
`PARENT_STATUS=blocked`、`PARENT_WAITING_FOR` 與 `PARENT_NEXT`，以保留等待 #577 的
blocker，避免提前解阻。

## 2026-12-28 再查核：尚未可接回的前置阻塞

本次重新讀取機器狀態與 GitHub 後，PR #577 並非可等待合併的候選：目前 head 已是
`8856ec099fb550c166287fc7579218c9baa8e925`，仍為 OPEN，且其對應任務
`CI-FAST-THEN-FULL-20261227` 是 `blocked`。其 `next` 明載 active release 的
`github_bus.py::_non_full_run`／`_workflow_matches_spec` 仍把 GitHub 顯示的
`pr-fast <SHA>`、`pr-full <SHA>` 當成不匹配；修正不在 #577 的既有 write scope，
必須另行派發、合併並啟用後，#577 才能重新 handoff／審查／合併。

因此父卡的具體下一步更新為：Supervisor 先建立並完成 active release
`github_bus.py` 對 path 與 `pr-fast`／`pr-full` run-name 的辨識修復，然後解除並接回
`CI-FAST-THEN-FULL-20261227`，使 PR #577 合併 `dev`；最後才讓父卡 PR #586 以新的
`dev` 基線重跑完整 lifecycle。此 helper 沒有跨卡寫入權，不能自行把這段 next 寫入
父卡 machine truth；上一次跨卡嘗試的 guard 結果仍是 `Dispatched worker cannot mutate a different task`。

這個前置阻塞也由本 helper 的 PR #589 佐證：`d726cb7245154bc28564a90c9ef38c70f79725b9`
已獲核准後，其 `pull_request` **PR 合併結果** run `52183053977` 的 `validate` job
`161364912535` 實際檢出 `f99346e6ff18d5a67a59da0b86bcf66d50b3feb2`，PR head 為
`d726cb7245154bc28564a90c9ef38c70f79725b9`，仍得到同樣三個
`test_selection_on_the_current_repository` failure（3 failed、8,620 passed），而兩個
DB jobs 均 SUCCESS。其失敗輸出逐一指出 `services/billing/export.py`、
`tools/development-orchestrator/common.py`、`AGENTS.md` 三個變更路徑都仍選入
`tests/voice_evidence_test.py`；這是舊 `dev` selector assertion，並非本 helper 文件
變更造成的行為。

## 驗收與證據對照

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| 1. 診斷父卡仍 blocked | 父卡 diff 與 hosted `validate` job。 | PR 合併結果及 dev direct-push 均 3 failed／8,620 passed，證實失敗早於父卡。 | `gh pr view 586 --json ...` 退出碼 0；run 52171938542/job 161328869595（checked-out `de4de010…`、head `eb121ea7…`）；run 52115917462（direct `7c4303f9…`）。 | 未重跑 hosted；DB、瀏覽器、外部整合不是此文件本機驗證。 |
| 2. 僅作 task-scoped 診斷／文件變更 | 本檔；`scripts/ci_select_tests.py::select` 與三個 assertion。 | `b3561a75` 的 probe 把 `dict[str, list[str]]` 當 tuple 序列而 `StopIteration`；本次改以測試路徑索引理由清單，再驗證 opaque 理由，並保留真實 fail／缺環境 ERROR 的分列。 | 上述最終 `python3 -c` probe 原樣實跑、讀取標準輸出且退出碼 0；selector suite 為 3 failed、633 passed、2 errors。 | 本機缺 CI `.venv`；兩個 ERROR 不算通過。未啟動 DB、瀏覽器或外部整合。 |
| 3. task-scoped commit／push／PR 與靜態檢查 | 僅本檔；PR [#589](https://github.com/ajoe734/travel-ai-platform/pull/589)。 | `129ecd47` → `b3561a75` → 已核准的 `d726cb72`；後者在 PR 合併結果 run `52183053977`（實際檢出 `f99346…`）遇舊 `dev` selector failure。`16da3c4e` 定位新的 release 前置；本輪以新 branch HEAD 普通 push 交審，不改寫已發布歷史。 | `python3 scripts/validate_repository.py`、`python3 scripts/check_secret_hygiene.py`、`git diff --check` 均退出碼 0；提交／push 後以 `git ls-remote` 核對遠端與 PR head。 | PR 更新後的 hosted CI 待平台執行；不可把本機文件檢查當 DB、瀏覽器或外部整合。 |
| 4. 父卡具體下一步 | 父卡快照：`status=blocked`、`waiting_for=Antigravity2`、`last_update=2026-12-27T21:49:27Z`；`ai_status.py` 兩個 transition symbols。 | 跨卡寫入被 guard 拒絕：`Dispatched worker cannot mutate a different task`；父卡未異動。先修並啟用現役 `github_bus.py`，再讓 #577 合併 `dev`，最後才重跑父卡 lifecycle。 | `AI_NAME=Codex2 .../ai-status.sh show DEV-FIX-9ED733FCA047F00E` 退出碼 0；不直接改 `ai-status.json`。 | 等 release repair、#577 merge、hosted CI 與父卡重跑 lifecycle；本 task 無權寫父卡 machine truth。 |
| 5. 2026-12-28 前置卡再查核 | `CI-FAST-THEN-FULL-20261227` task `next`、PR #577／#589 與 active release 所述 `github_bus.py` symbols。 | 舊記錄僅等待 #577；新版確認 #577 本身為 blocked。PR #577 的 `pr-fast` PR 合併結果 run `52183484069` 已 SUCCESS：PR head `8856ec09…`、實際檢出 `5e7bb1c…`；REST API 回傳 `name='pr-fast 8856ec…'`、`path='.github/workflows/repository-validation.yml'`，與現役嚴格 `run.name == workflow` 不匹配。 | `ai-status.sh show CI-FAST-THEN-FULL-20261227`、`gh pr view 577`、`gh api repos/ajoe734/travel-ai-platform/actions/runs/52183053977`、`gh api repos/ajoe734/travel-ai-platform/actions/runs/52183484069` 均退出碼 0；後者的 `validate-fast` job `161368421552` 日誌印出上述 PR head／實際檢出 SHA；#577 head 未進 `origin/dev`。 | 不修改 #577、active release 或父卡；需 Supervisor 派發 release recognition 修復，並完成後續 review／CI／merge。 |

## 限制

本 helper 只修改此 artifact，不變更父卡分支、hosted CI、active release 或 task-board
state files。hosted CI、DB、瀏覽器及外部整合均未在此宣稱通過。
