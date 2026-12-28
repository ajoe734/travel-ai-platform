# FV1-UI-MERCHANT-DEV-3 解阻診斷紀錄

**共用選案修正已進入 `dev`，可由 Supervisor 核對阻塞後接回 [#575](https://github.com/ajoe734/travel-ai-platform/pull/575)。**
直接父卡 `FV1-UI-MERCHANT-DEV-3` 沒有未滿足的相依卡。原 `validate` 失敗來自
`7c4303f98e0927f2c5c78de315c23c4196b2bc0a` 上的選案測試。
[#586](https://github.com/ajoe734/travel-ai-platform/pull/586) 已於 2026-12-28 20:46:17 UTC
合併為 [`62d8426d3dc2ac636beb1a14bedaccf10299483e`](https://github.com/ajoe734/travel-ai-platform/commit/62d8426d3dc2ac636beb1a14bedaccf10299483e)。
#575 可直接同步這份主線，無須等 #577 的工作流改版。

## 首個失敗斷言與對照

下表均為 GitHub 的 PR 合併結果。分支 head、實際檢出版本及合併至主線的版本分開記錄。

| PR 與 head | 實際檢出 SHA | 可查回的結果 |
| --- | --- | --- |
| [#588](https://github.com/ajoe734/travel-ai-platform/pull/588) 純文件 `2fd985b933420a902e9a9a7e4b302b7fb0c17132` | `0548f768b9ee4d4aca7f62af2d695de938c647b8` | [52188748252/1，validate 第 8 步](https://github.com/ajoe734/travel-ai-platform/actions/runs/52188748252/job/161383206773) 3 失敗、8620 通過。兩項 DB 工作成功。 |
| #575 排程授權 `b91274f9ed8e40af7863415cfe51e9a0119b4a28` | `dd3c9d82fd497fd565501beac68874228952b2c8` | [52145621802，validate](https://github.com/ajoe734/travel-ai-platform/actions/runs/52145621802/job/161244433280) 同三例失敗、8622 通過。`db-migration-lifecycle`、[`db-repository-tests`](https://github.com/ajoe734/travel-ai-platform/actions/runs/52145621802/job/161244433639) 與 [Workbench 兩項工作](https://github.com/ajoe734/travel-ai-platform/actions/runs/52145621758) 成功。 |
| #586 共用修正 `bae932c221afdf9e2914bbc92300d45aaea28e74` | `2d57ea25c6a7a75021f70521ce8ca70327131b42` | [52372944278/1，validate](https://github.com/ajoe734/travel-ai-platform/actions/runs/52372944278/job/161993761918) 六個選案案例全過，非 DB 測試 8623 通過。兩項 DB 工作成功。此結果只屬於 #586。 |

#588 首敗位於 `tests/ci/test_ci_select_tests.py:1624` 的
`test_selection_on_the_current_repository`。輸入 `services/billing/export.py` 時，
`full == []` 及選中 `tests/full_v1/billing/` 兩項成立，但
`assert not any(path.startswith(excluded) for path in selected)` 得到 `assert not True`。
`excluded` 是 `tests/voice_evidence_test.py`。另兩筆輸入為
`tools/development-orchestrator/common.py`、`AGENTS.md`，失敗在同一行。

在 `2fd985b9` 執行 `python3 -B -m pytest -p no:cacheprovider -q tests/ci/test_ci_select_tests.py::test_selection_on_the_current_repository --tb=short`，
退出 1，重現 3 失敗、3 通過。`scripts/ci_select_tests.py` 的 `Repository.reach` 從該語音測試經
`services/application/offers.py`、`http.py`、`booking.py` 追到 `services/application/__main__.py:197`。
`workbench_assets` 可接收動態目錄，無法靜態判定讀取範圍，`select` 因此每次納入該測試。
#586 保留選案器，改為明確驗證三例應納入、其餘三例仍排除各自的對照項。

### 本分支同步前後

- 單檔提交 `4f1d53845ba1c9f3c2830dccc0a113373bb6e993` 以 `7c4303f9` 為基線。
  `python3 -B scripts/ci_select_tests.py --base origin/dev --head HEAD` 選出 40 檔，
  以 `python -B -m pytest -p no:cacheprovider -q --tb=short --disable-warnings` 執行該清單，
  退出 1，2465 通過、47 警告，僅上述三例失敗。
- 正常合併 `origin/dev` 得 `82e73f57f1c19cb4c81e4a2a1f09b5fb175ededa`。重驗上述 pytest 節點，
  六例全過，退出 0。另以 pytest 執行 `tools/development-orchestrator/test_github_bus.py`
  的 `FullCiGateAndTriggerTests` 兩例 `test_dynamic_run_name_identity_accepts_only_same_pr_head_forms`
  及 `test_approved_candidate_ci_failure_is_not_auto_recovered`，兩例通過，退出 0。
  這些是本機回歸，派工器實際載入版本仍須另查。

## 父卡接回順序

1. **共用修正已核對**　`DEV-FIX-9ED733FCA047F00E` 已從草稿的 `eb121ea7` 前進到
   Claude 核准且 CI 成功的 `bae932c2`。看板於 20:48:25 UTC 記錄 `done`、`merge_sha=62d8426d…`。`git fetch origin` 後，
   `git merge-base --is-ancestor 62d8426d origin/dev` 和 `git diff --exit-code 62d8426d bae932c2` 均退出 0。
   `git diff --exit-code 62d8426d 8856ec09 -- tests/ci/test_ci_select_tests.py` 退出 0，
   與 [#577](https://github.com/ajoe734/travel-ai-platform/pull/577) 的選案測試同為 blob
   `f06fd62347ef277f621e12d1355d42efd9bf0ba6`。
2. **交回 #575**　Supervisor 核對父卡仍為同一阻塞、沒有更新的阻塞或外部閘門，再經解阻卡合併交易或
   `resume-blocked` 交回原負責人。保留 `codex2/fv1-ui-merchant-dev-3` 的 `b91274f9` 和歷史審查，
   解除舊候選鎖定後在原工作樹正常 `git merge origin/dev`。補齊下列證據、驗證、普通推送，
   以新 SHA 交未參與實作的異家審查者並收齊同版完整 CI。若失敗，從新日誌第一個失敗斷言定位。
3. **另行接回 #577**　本輪派工器 release `54087340` 的 `github_bus.py` 中 `_non_full_run` 和
   `_workflow_matches_spec` 仍比對固定名稱。[52183484069/2](https://github.com/ajoe734/travel-ai-platform/actions/runs/52183484069/job/161368421552)
   的 API 名稱為 `pr-fast 8856ec099fb550c166287fc7579218c9baa8e925`，PR 實際檢出
   `5e7bb1cdd922ace7174267b9efc30b68a84ac99d`，只有快速檢查成功。#586 的 `_pr_run_kind` 配合
   工作流路徑、PR 事件和 head 辨識動態名稱。由 Supervisor 依原生換版流程核對載入版本與心跳，
   再交 `CI-FAST-THEN-FULL-20261227` 同步去重、重交獨審及完整 CI。取消紀錄的恢復機制不適用於上表的斷言失敗。

### 交由 Supervisor 寫入父卡的下一步

> #586 已合入 dev（62d8426d）。請 Codex2 在 #575 原分支保留 b91274f9 並合併 origin/dev，
> 先重驗選案六例，再查驗授權在閘道後失效時的 PostgreSQL 回滾與批次隔離。
> 重新驗證原操作鍵、授權和排程回歸，以新 SHA 交異家獨審、完整 CI。商家 UI 仍由 FV1-UI-MERCHANT 驗收。

### #575 還缺哪些證據

- `b91274f9` 的 `reviewed_sha` 有值，但 `candidate_review_handoff` 為空且 `ci_status=failure`。
  `services/execution/engine.py::_default_schedule_auth_check` 的唯讀預覽與派送重驗共用
  `services/authorization/service.py::_require_grant_effective`。接回時核對預覽不鎖列、不消耗額度，
  實際派送仍須驗證租戶、範圍、版本與完整授權。
- 上表 #575 的 PostgreSQL 工作有 1698 例通過。`tests/db/full_v1_execution/test_standing_rule_schedule.py`
  兩例涵蓋派送前暫停、恢復後原鍵一次、撤回、到期、範圍不符及跨租戶。閘道通過後才在
  `mark_dispatched_authorization` 拒絕的三筆案例見 `tests/full_v1/execution/test_schedule_authorization_isolation.py`
  的記憶體替身。上述兩例未驗到這個時間點的 PostgreSQL savepoint 回滾。
- 請父卡補核或補齊原版失敗與修正版的隔離 PostgreSQL 證據。經 `ExecutionWorker.run_due_schedules`
  驗證三筆依序 `DISPATCH / BLOCK / DISPATCH`，中間筆留下 `execution.schedule_blocked`，沒有
  attempt、租約、`SENT` 或渠道寫入。已送出及 `UNKNOWN` 只查原鍵。直接派送仍拋授權錯誤，
  非授權例外向外傳遞。重新跑執行、授權、DB 與適用的瀏覽器回歸，分列模擬渠道與實際 DB 結果。

### 商家驗收母卡的邊界

`FV1-UI-MERCHANT` 仍為 `backlog`，相依 `FV1-UI-TRAVELER` 與 `FV1-ONBOARD-AUTO-QUESTION-BANK-20261226`。
#571 持續規則生命週期與 #572 受管入口已合入，#575 僅處理排程授權。於 `7c4303f9` 與 `b91274f9`
內容相同的 `clients/full_v1/application.mjs`，以 Node 的 `application(fetchSession)` 預設入口、不注入
`domains`，用具 `workbench:read`、`workbench:write` 的 `MERCHANT_USER` 呼叫 `read`。
`knowledge`、`source`、`relationships`、`connection`、`rules`、`settings` 均回
`CAPABILITY_UNAVAILABLE`，計數用的 `fetchSession` 呼叫 0 次。這只確認讀取缺口。
六組正式讀寫、寫後重讀與拒絕、持續規則預覽／保存／暫停／撤回、設計稿、瀏覽器與實機仍由母卡驗收。

## 交接與驗證紀錄

接回 [#588 原候選](https://github.com/ajoe734/travel-ai-platform/commit/2fd985b933420a902e9a9a7e4b302b7fb0c17132)
及 generation `8745b02c642b427294229bf1abc07584`。Antigravity 對 `15a94e63` 退修，
之後核准 `84166e0a`、`7b7ff2a4`、`bcd70e0f`、`2fd985b9`。[52179247794](https://github.com/ajoe734/travel-ai-platform/actions/runs/52179247794)
屬於 `84166e0a`。以基準 `8817d0f51423e85b2d7dee305d22cb49b625bc70` 的指定草稿
`e5d22ac089d8a440a960ff7eae291cb235a37ce2` 逐段比對後，只接回本檔。新候選由 Claude 獨立審查。

| 驗收項 | 本輪依據與結果 | 限制與接續 |
| --- | --- | --- |
| 定位父卡阻塞 | `ai-status.sh show` 分卡查詢、`gh pr view`、GitHub Actions job 日誌及上述 pytest 重現。#575 與 #588 首敗一致，#586 六例通過。 | 保留各自的 head 和實際檢出 SHA。 |
| 僅修改指定文件 | `git diff --check`、`python3 scripts/validate_repository.py` 均退出 0。`rg` 搜尋本檔過時開卡指示、舊候選重試指示及失效段落引用，退出 1（零命中）。`node --input-type=module` 六組讀取探針退出 0。 | 本機未啟動服務、DB、瀏覽器或供應商操作，未部署。 |
| 提交、推送與 PR | 新分支 `codex/fv1-ui-merchant-dev-3-unblock-manual-unblock` 保留 #588 的歷史。以 `git rev-parse HEAD`、`git ls-remote` 與 PR 的 `headRefOid` 核對完整 SHA，交審回執記錄新候選、PR、快速檢查結果。 | 舊核准與 CI 不沿用，合併另由 GitHub bus 收證。 |
| 回報父卡下一步 | 前輪跨卡 `progress` 遭拒，訊息為 `Dispatched worker cannot mutate a different task`。本輪唯讀確認父卡 `blocked`、`waiting_for=Codex2`、`last_update=2026-12-27T21:58:24Z`。 | 經本卡交接傳遞「父卡接回順序」第 2 步。Supervisor 於原生交易後核對 `resolved_parent_at`、`resolved_parent_next` 與父卡 `next`。若尚有阻塞，合併前保留 `blocked` 及等待對象。本輪未跨卡寫入或代驗。 |
