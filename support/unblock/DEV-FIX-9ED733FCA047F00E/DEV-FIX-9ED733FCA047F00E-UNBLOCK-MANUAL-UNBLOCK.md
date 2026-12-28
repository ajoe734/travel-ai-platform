# DEV-FIX-9ED733FCA047F00E 解阻診斷

更新：2026-12-29（重驗版本：合併 `origin/dev` `0c2bf831` 後的 `afcfbc6d707d5b3e9f5b40d923005b6d624e9401`；其後只改本文件）

## 結論

**父卡 `DEV-FIX-9ED733FCA047F00E` 的阻塞已解除，狀態為 `done`，不需重開或重跑。**

- 原阻塞是 `dev` `7c4303f9` 上三個過時的選案斷言，不是父卡要修的取消執行重算缺陷。
- 父卡 PR [#586](https://github.com/ajoe734/travel-ai-platform/pull/586) 已自行帶入斷言修正，於 2026-12-28 20:46:17Z 合併為
  `62d8426d3dc2ac636beb1a14bedaccf10299483e`。看板於 20:48:25Z 記錄 `done`、`merge_reachability=verified`。
- 現役派工器已換到 `62d8426d` 並持續運作。
- 舊版文件要求先合併 #577 才能重跑父卡，該順序已失效並移除。#577 是另一張卡的後續工作，見「#577 的現況」。

- 本卡自己的 #589 另有一個阻塞：GitHub 上的 PR 差異過時，使合併閘門誤要求 Workbench browser。已刷新並驗證，見「#589 完整檢查缺件」。

本卡只修改這份文件，並對 #589 重送一次相同的目標分支 `dev`。沒有改動產品碼、選案器、派工器或其他任務的狀態。

## 原阻塞的定位

`test_selection_on_the_current_repository` 有三例失敗。變更路徑為 `services/billing/export.py`、
`tools/development-orchestrator/common.py`、`AGENTS.md` 時，舊斷言都要求排除 `tests/voice_evidence_test.py`，
但選案器每次都會選入它。

- 匯入鏈：`tests/voice_evidence_test.py -> services/application/offers.py -> services/application/http.py -> services/application/booking.py -> services/application/__main__.py`。
- `services/application/__main__.py:197` 的檔案位置是動態的，選案器無法追蹤，所以保守選入。
- 起因：#572 `f1ac4169` 改動 `services/application/__main__.py` 後，#546 沿用舊綠燈合併，斷言未同步。
- #586 保留選案器行為，改正斷言：三例明確要求選入，另三例仍要求排除各自的對照項。

### Hosted 執行紀錄

`pull_request` 執行測的是 **PR 合併結果**，實際檢出 SHA 與 PR head 不同。`push` 執行直接檢出該 SHA。
各列的 `db-migration-lifecycle` 與 `db-repository-tests` 都成功。

| Run／`validate` job | 事件與對象 | PR head SHA | 實際檢出 SHA | `validate` 結果 |
| --- | --- | --- | --- | --- |
| [52115917462](https://github.com/ajoe734/travel-ai-platform/actions/runs/52115917462)／`161149363716` | `push`，`dev` 基線 | 不適用 | `7c4303f98e0927f2c5c78de315c23c4196b2bc0a` | 3 failed、8620 passed |
| [52171938542](https://github.com/ajoe734/travel-ai-platform/actions/runs/52171938542)／`161328869595` | #586 舊候選 | `eb121ea7cbfb4e90e7144ba6c989f677e37300cf` | `de4de0102927c06ac48350549bb4ade6ec076beb` | 3 failed、8620 passed |
| [52183053977](https://github.com/ajoe734/travel-ai-platform/actions/runs/52183053977)／`161364912535` | 本卡 #589 | `d726cb7245154bc28564a90c9ef38c70f79725b9` | `f99346e6ff18d5a67a59da0b86bcf66d50b3feb2` | 3 failed、8620 passed |
| [52187235391](https://github.com/ajoe734/travel-ai-platform/actions/runs/52187235391)／`161378467009` | 本卡 #589 | `d32bf012bbd620231bed978c31abda322a7b9d76` | `2c5d63fe6899b0c26e9a13cf3c6a4cffeacdca63` | 3 failed、8620 passed |
| [52372944278](https://github.com/ajoe734/travel-ai-platform/actions/runs/52372944278)／`161993761918` | #586 最終候選 | `bae932c221afdf9e2914bbc92300d45aaea28e74` | `2d57ea25c6a7a75021f70521ce8ca70327131b42` | 8623 passed |
| [52382220783](https://github.com/ajoe734/travel-ai-platform/actions/runs/52382220783)／`162025364788` | `push`，#586 合併後的 `dev` | 不適用 | `62d8426d3dc2ac636beb1a14bedaccf10299483e` | 8623 passed，含六項選案 |

失敗的四次都是同三例。本卡兩次失敗的分支只有這份文件，失敗來自當時的 `dev`。

### 本機重驗

| 檢查 | `7c4303f9`（舊版，沿用前輪紀錄） | `afcfbc6d`（本輪實跑） |
| --- | --- | --- |
| 六項選案 | 3 failed、3 passed（由整檔結果分列） | 6 passed，退出碼 0 |
| 選案測試整檔 | 3 failed、633 passed、2 errors | 636 passed、2 errors，退出碼 1 |
| 下方探針 | 退出碼 0 | 退出碼 0 |

整檔的退出碼 1 只來自兩項 setup ERROR：`test_candidates_match_the_current_collection` 與
`test_static_references_cover_what_the_current_collection_used`。本機缺少 CI `.venv` 的套件，收集測試時有 94 個檔案出錯。
這兩項在本機列為**未驗**，不算失敗也不算通過。它們在 hosted run 52382220783 中都通過。

探針直接呼叫正式的 `Repository` 與 `select`：

```bash
python3 -c 'import json; from scripts import ci_select_tests as ci; repo=ci.Repository(ci.ROOT); changed=["services/billing/export.py", "tools/development-orchestrator/common.py", "AGENTS.md"]; rows=[]
for path in changed:
 full, selected=ci.select(repo,[ci.Change("M",path,"100644")]); reasons=selected["tests/voice_evidence_test.py"]; rows.append((path, full, reasons))
assert all(not full for _, full, _ in rows); assert all(any("services/application/__main__.py:197 檔案位置的來源太複雜，追蹤不完" in reason for reason in reasons) for _, _, reasons in rows); print(json.dumps(rows, ensure_ascii=False))'
```

本輪輸出三筆，`full` 都是空清單，理由都是
`每次都選：services/application/__main__.py:197 檔案位置的來源太複雜，追蹤不完`。
新舊版結果相同符合預期，因為 #586 改的是斷言，不是選案器。

## 派工器換版

| 項目 | 紀錄 |
| --- | --- |
| 啟用 | `.artifacts/orchestrator-release.json` 的 `active` 為 `orchestrator-62d8426d…`，`activated_at` 為 2026-12-28 21:29:11Z，前一版為 `54087340` |
| 程序 | PID `3261866`，21:29:13Z 啟動 |
| 心跳 | `.orchestrator/state.json` 的 `last_heartbeat_at` 由 22:06:37Z 前進到 22:11:32Z，兩次讀取為同一 PID |
| 換版後的實際交付 | `CI-FAST-THEN-FULL-20261227-UNBLOCK-PLANNING-DECISION` 於 21:46:20Z 以 `43a7eb5fcad97dec8e68b31b0ad09ee24ece0195`（PR [#590](https://github.com/ajoe734/travel-ai-platform/pull/590)）交審 |

`43a7eb5f` 只證明新版派工器能派工並收下交付。它在 21:54:56Z 被退修，已由 `920155324dbbe14b6f71ff20d17601830b4ad0a2` 接續，不是核准紀錄。

### 動態執行名稱辨識

舊版 `54087340` 的 `_non_full_run` 與 `_workflow_matches_spec` 要求 `run.name` 等於工作流名稱，
但 GitHub API 對 #577 回傳的是 `pr-fast <SHA>` 這類名稱。#586 新增 `_pr_run_kind`，改以工作流路徑、PR 事件和 `head_sha` 一起辨識。

- 對 #577 head 的兩筆實際執行，分別載入兩個 release 的 `github_bus.py` 呼叫 `_workflow_matches_spec`：`54087340` 辨識 0/2，`62d8426d` 辨識 2/2。
- `_non_full_run` 在 `62d8426d` 分別回傳 `pr-fast` 與 `pr-label-only`，不會把它們當成完整檢查。
- `test_dynamic_run_name_identity_accepts_only_same_pr_head_forms` 與 `test_approved_candidate_ci_failure_is_not_auto_recovered`：2 passed，退出碼 0。

## #589 完整檢查缺件

候選 `9063868cf5c772d863cbba7ba092096ae8253263` 於 2026-12-28 23:01Z 獲核准，23:17:15Z 因「Workbench browser 未出現」退回。
這不是測試失敗：同版 run [52398330105](https://github.com/ajoe734/travel-ai-platform/actions/runs/52398330105) 的三項必要工作全部成功，
`validate`（job `162080096602`）為 8697 passed，實際檢出 PR 合併結果 `50ccc95049eee804120a6ff44f64095cb1079d50`。

原因是兩邊看到的變更檔案不同：

| 來源 | 比較基準 | 變更檔案 | 符合 Workbench browser `paths` |
| --- | --- | --- | --- |
| 閘門 `github_bus.py::fetch_pr_changed_files`（`pulls/589/files`） | PR 紀錄的 `base.sha` `7c4303f9` | 11 | `services/publication/schedule.py`、`services/publication/worker.py` |
| 與 `dev` 的實際差異（`compare/dev...9063868c`） | `0c2bf831` | 1（本文件） | 無 |

- 兩個 publication 檔案來自已合併的 #592 `5d14764d`，隨合併 `dev` 進入本分支，不是本卡的變更。
- 合併 `dev` 後推送時，GitHub 沒有更新 #589 的 `base.sha`。
- 這個 head 沒有任何 Workbench browser 執行，與實際差異不符合 `paths` 一致。閘門會一直等不到它，重送同一候選也一樣。
- `_cancelled_full_ci_retry` 只在必要工作流全部缺件時重查逾時。這次是一項成功、一項缺件，所以不會自行恢復。

處理方式是對 #589 重送相同的目標分支，讓 GitHub 重算差異。目標分支、候選 SHA 和檢查規則都沒有改變：

```bash
gh api -X PATCH repos/ajoe734/travel-ai-platform/pulls/589 -f base=dev
```

| 項目 | 刷新前 | 刷新後 |
| --- | --- | --- |
| `base.sha` | `7c4303f98e0927f2c5c78de315c23c4196b2bc0a` | `324de116179a848123564e0e3184aaf1d56e4768` |
| 變更檔案數 | 11 | 1 |
| 閘門對 `9063868c` 的判定 | `missing_workflow_run`（看板紀錄） | `satisfied=true`，Workbench browser 為 `not_required`／`no_matching_paths` |

刷新後的判定是以現役 release `62d8426d` 的 `evaluate_full_ci_gate` 和正式設定唯讀執行，退出碼 0。
刷新前的 11 檔可用 `git diff --name-only 7c4303f9...9063868c` 重現。

**未處理的限制：** 閘門仍直接採用 PR 檔案清單，沒有核對 `base.sha` 是否過時，`dev` `324de116` 的 `github_bus.py` 也相同。
其他合併過 `dev` 的 PR 可能再遇到，屆時可用同一方式刷新。永久修正屬於派工器變更，不在本卡範圍，需由 Supervisor 另行派工。

## #577 的現況

PR [#577](https://github.com/ajoe734/travel-ai-platform/pull/577) 屬於 `CI-FAST-THEN-FULL-20261227`，不是父卡的前置條件。
本輪查詢為 OPEN，head 為 `8856ec099fb550c166287fc7579218c9baa8e925`，該卡已由 `blocked` 轉為 `in_progress`（2026-12-28 23:16Z 更新）。

| 類別 | 結果 |
| --- | --- |
| 快速檢查：**成功** | run [52183484069](https://github.com/ajoe734/travel-ai-platform/actions/runs/52183484069) 第 2 次，`validate-fast` job `161368421552`，8627 passed。屬 PR 合併結果，實際檢出 `5e7bb1cdd922ace7174267b9efc30b68a84ac99d`。API 名稱為 `pr-fast 8856ec09…`，路徑為 `.github/workflows/repository-validation.yml` |
| 完整檢查：**缺件** | 此 head 沒有 `pr-full` 執行。run 52183484069 的 `db-migration-lifecycle`、`db-repository-tests`，以及 run [52183484056](https://github.com/ajoe734/travel-ai-platform/actions/runs/52183484056)（`pr-label-only`）的 `workbench-browser`、`workbench-api-browser` 都是 SKIPPED，不能當成通過 |

舊文件列出的派工器辨識前置已由 #586 完成並啟用。#577 的選案測試檔與 `62d8426d` 相同。
後續由該卡同步 `dev`、重新交審並取得同版完整檢查，決議見 #590，本卡不代為處理。

## 候選版本順序

全部保留在 #589 的同一分支，沒有改寫已推送的歷史。

| 順序 | SHA | 內容與結果 |
| --- | --- | --- |
| 1 | `129ecd47aafc370073ec008f55d40f563bca1c10` | 首次診斷。退修五項 |
| 2 | `b3561a75079de3dac612830445723af46017bed7` | 補齊五項。探針把 `dict[str, list[str]]` 當成 tuple 序列，原樣執行得到 `StopIteration`，退修 |
| 3 | `d726cb7245154bc28564a90c9ef38c70f79725b9` | 修正探針並獲核准。完整檢查遇到 `dev` 的三例失敗 |
| 4 | `16da3c4eaff56c884eebf0b12679e79aaa13d444` | 補充派工器辨識前置。退修兩項，run 52186437758 已取消 |
| 5 | `d32bf012bbd620231bed978c31abda322a7b9d76` | 補執行證據的檢查點，未交審。hosted 仍為同三例失敗 |
| 6 | `9063868cf5c772d863cbba7ba092096ae8253263` | 合併 `origin/dev` `0c2bf831`（`afcfbc6d`）並依現況改寫，獲核准。必要檢查全部成功，因閘門誤判缺件退回 |
| 7 | 本輪候選 | 補充「#589 完整檢查缺件」。完整 SHA 記於交審紀錄 |

`d726cb72` 與 `9063868c` 的核准只適用各自版本，不沿用到本輪。

## 退修逐項處理

| 來源 | 退修內容 | 處理 |
| --- | --- | --- |
| `129ecd47` (1) | #586 執行未標明 PR 合併結果與實際檢出 SHA | 「Hosted 執行紀錄」分列 PR head 與實際檢出 SHA，並列 `dev` 直接檢出基線 |
| `129ecd47` (2) | 接回路徑不符看板，有提前解阻風險 | 當時須等 #577 的指示已失效。父卡為 `done`，整合本卡不會再改寫它，見驗收第 4 項 |
| `129ecd47` (3) | 驗收對照不完整 | 「驗收對照」逐項涵蓋四項 |
| `129ecd47` (4) | 環境 ERROR 誤述，證據只在暫存檔 | 「本機重驗」分列 fail 與 ERROR，探針可直接重跑 |
| `129ecd47` (5) | 未用繁體中文 | 全文繁體中文 |
| `b3561a75` | 探針與正式回傳型別不符 | 沿用 `d726cb72` 的修正，本輪原樣重跑退出碼 0 |
| `16da3c4e` (1) | run 52183053977 缺實際檢出 SHA，run 52183484069 未交代來源與 API 名稱 | 兩者分別補在「Hosted 執行紀錄」與「#577 的現況」 |
| `16da3c4e` (2) | 候選順序漏列 `d726cb72`，探針修正歸屬錯誤 | 「候選版本順序」補齊，修正歸於 `d726cb72` |
| `9063868c` 完整檢查 | Workbench browser 缺件 | 已刷新 PR 差異，閘門判定改為不需要該工作流 |
| `16da3c4e` 提醒 | 基底停在 `7c4303f9` 時完整檢查會重複失敗 | 已合併含 `62d8426d` 的 `dev`，本機六項選案全過 |

## 驗收對照

| 驗收項 | 原始碼依據與修改位置 | 舊版 → 修正版結果 | 命令、退出碼、執行版本 | 未驗項與限制 |
| --- | --- | --- | --- | --- |
| 1. 診斷父卡為何仍阻塞 | `scripts/ci_select_tests.py::select`、`tests/ci/test_ci_select_tests.py::test_selection_on_the_current_repository` | `7c4303f9` 3 failed → `62d8426d` 8623 passed（皆為 `dev` push） | 探針退出碼 0；`python3 -B -m pytest -p no:cacheprovider -v tests/ci/test_ci_select_tests.py::test_selection_on_the_current_repository` 6 passed，退出碼 0（`afcfbc6d`） | 本機兩項收集測試因缺套件未驗 |
| 2. 只做本卡範圍內的變更 | 僅本文件 | 不適用（純文件） | `git diff --name-only origin/dev` 只列本文件，退出碼 0 | 本機未執行 DB、瀏覽器或外部整合，不宣稱通過 |
| 3. commit／push／PR 證據 | 原 PR [#589](https://github.com/ajoe734/travel-ai-platform/pull/589)，分支 `codex2/dev-fix-9ed733fca047f00e-unblock-manual-unblock` | 見「候選版本順序」 | `python3 scripts/validate_repository.py`、`python3 scripts/check_secret_hygiene.py`、`git diff --check origin/dev` 均退出碼 0。推送後核對本機、遠端與 PR head | 前一候選 `9063868c` 的 hosted 檢查全部成功。本輪新 SHA 要推送後才會執行，撰寫時尚無結果 |
| 4. 父卡的具體下一步 | `ai_status.py::unblock_parent_resolution_fields` | 父卡由 `blocked`（2026-12-27T21:49:27Z）→ `done`（2026-12-28T20:48:25Z） | `ai-status.sh show` 退出碼 0。以兩張卡的現況在記憶體呼叫該函式，回傳 `None` | 父卡沒有待辦。前輪跨卡寫入曾被拒（`Dispatched worker cannot mutate a different task`），本輪未再嘗試，結果由本卡交審紀錄傳遞 |

該函式只在父卡為 `blocked` 時才回寫，所以本卡合併後不會重開或覆寫父卡，也不再需要指定 `PARENT_STATUS`。
