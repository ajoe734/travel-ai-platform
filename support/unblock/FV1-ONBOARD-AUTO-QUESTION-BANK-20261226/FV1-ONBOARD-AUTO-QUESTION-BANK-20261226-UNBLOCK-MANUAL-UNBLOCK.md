# 自動題庫父卡的商家登入測試阻塞

父卡 `FV1-ONBOARD-AUTO-QUESTION-BANK-20261226` · 解阻卡 `FV1-ONBOARD-AUTO-QUESTION-BANK-20261226-UNBLOCK-MANUAL-UNBLOCK`

**父卡 [#650](https://github.com/ajoe734/travel-ai-platform/pull/650) 可以接回。** 2027-01-01 09:26 UTC，[#649](https://github.com/ajoe734/travel-ai-platform/pull/649) 已合入 `dev`（[`ec27e74d`](https://github.com/ajoe734/travel-ai-platform/commit/ec27e74d6c2ff63fb31cf6c523a4cff0ba561085)）。[三項倉庫驗證](https://github.com/ajoe734/travel-ai-platform/actions/runs/53115983696)和[兩項瀏覽器工作](https://github.com/ajoe734/travel-ai-platform/actions/runs/53115983689)均成功（#649 head `a0fcf828`，檢出 `48f4f2c1`）。

09:27 UTC 重新抓取 `origin/dev`，[#654](https://github.com/ajoe734/travel-ai-platform/pull/654) 的三個商家測試檔與主線逐檔相同，無須等 #654 另行合併。#650 仍為草稿，父卡 `blocked` 等待 Antigravity，沒有鎖定候選。原負責人 Claude 可在原分支同步、重測並交審。本卡只新增這份文件。

## 阻塞原因與驗證範圍

四項相依的 `ai-status.sh show` 結果均為 `done`，`candidate_sha = reviewed_sha = ci_sha` 且 `ci_status=success`。逐一執行 `git merge-base --is-ancestor <merge_sha> e391ed11` 均退出 0，包含看板可達性仍為 `unknown` 的 #645。

| 相依 | PR | 已在基線的合併提交 |
| --- | --- | --- |
| `FV1-ONBOARD-DYNAMIC-VERTICAL-20261226` | #538 | `8f7fbffa` |
| `FV1-ONBOARD-AUTO-QUESTION-BANK-20261226-DEV-2` | #541 | `3990ad2b` |
| `VOICE-E2E-TRAVEL-01-DEV-71` | #544 | `288ae60e` |
| `FV1-RAG-ANSWER-QUALITY` | #645 | `6d7694bb` |

[#650 前次快速檢查](https://github.com/ajoe734/travel-ai-platform/actions/runs/53106845064/job/164451900796)（head `66e152bb` → 檢出 `bd7f5618`）與[本次快速檢查](https://github.com/ajoe734/travel-ai-platform/actions/runs/53113616611/job/164472791665)（head `78b888a8` → 檢出 `e592145a`）都退出 1。兩版只差父卡驗收文件。兩次各有 23 個相同的失敗案例，與本機基線和父卡逐項比對一致，分布為商家連線 9、規則 9、設定 5。

- **商家登入**　以 `test_merchant_connection.py::test_renewal_rechecks_both_operations_and_session_after_pending_check[read_consent]` 為例，`test_http_entrypoint.py::managed_store` 固定在 `2026-12-31T17:00:00Z`，登入期限加一分鐘。首次讀取就被 `services/application/threads.py::create_application` 內的 `BoundSessions.resolve` 依主機 UTC 判為到期，`Application._context` 回 401，尚未進入預期成功的讀取。#654 讓測試的 UTC 取時跟隨 `db.today`，鎖等待後的 `store_session_time` 另用 `transaction_time` 模擬資料庫取時。`test_managed_login_expires_at_database_deadline` 保留期限前 200、當刻 401 的驗證。正式登入檢查未變。
- **#654 合併前試合**　`github_bus.py::integrates_cleanly_with_dev` 另跑派工器測試。`DEV-FIX-9EDC5C2523458903` 在 07:46 UTC 的 `candidate_premerge_check_failed` 記錄 1,627 項中 2 項失敗，尾端為 `test_supervisor_tick.py:847` 的 `0 != 1`。模擬 worker 的最後活動固定在 `2026-12-31T23:59:00Z`，會觸發停滯判定。另有模擬報告固定在 `2027-01-01T00:00:00Z`，以主機時鐘計算時超出 3,600 秒有效期。#649 用相對時間模擬活動與冷卻，並讓報告與取時使用同一測試時鐘。這些測試檔都在父卡寫入範圍外。
- **舊退修 F1**　Codex2 對 `a592d9fa`、`762c1a50`、`bbe7b8f2` 指出的正式入口漏通知另見 [#650 驗收 §9](https://github.com/ajoe734/travel-ai-platform/blob/78b888a8342d9815594c5561b1ae5ae1bd9f2fbc/specs/full_v1/source_context/question-bank.md)。本輪另驗證 `reconcile_document_index`、`withdraw_source_document` 缺少通知時在交易前拒絕，以及受管入口的索引、撤回與重播。父卡仍須以同步後的版本交審。

## 修正前後的證據

以 Python 3.12.3、pytest 8.3.4 和 `db/requirements.txt` 的版本執行。下列指令在倉庫根目錄產生試合併樹，未移動分支。重跑時將各版本用 `git archive <版本> | tar -x -C <獨立空目錄>` 匯出，從對應目錄執行測試。

```bash
base=e391ed11dc6ff54b86101bc2cc35f71e46a6c31a
parent=78b888a8342d9815594c5561b1ae5ae1bd9f2fbc
fix=59dc60af367cdb98acedc6581236ca60d7adfdbb
combined=a0fcf8281fd5191b8bf4bea9483a3c2f588cb18b
git merge-base --is-ancestor "$fix" "$combined"
git diff --exit-code "$fix" "$combined" -- tests/full_v1/application
tree=$(git merge-tree --write-tree "$parent" "$combined")
git diff --exit-code "$parent" "$tree" -- services scripts specs docs/operations/ragflow.md
landed=ec27e74d6c2ff63fb31cf6c523a4cff0ba561085
git diff --exit-code "$combined" "$landed"
git diff --exit-code "$fix" "$landed" -- tests/full_v1/application/test_{http_entrypoint,merchant_settings,recovery_operations}.py
test "$(git merge-tree --write-tree "$parent" "$landed")" = "$tree"
```

上述檢查均退出 0。把 #650 分別與 #649 和合併後的主線試合併，兩次均無衝突，產生的 Git tree 都是 `dac8fbe2ec8a005512a25ccddf4c2bae61a46fce`。

下表的 `app` 為 `tests/full_v1/application`，`src` 為 `tests/full_v1/source_context`。pytest 均以 `python3 -B -m pytest -p no:cacheprovider -q --tb=short` 執行。派工器兩例在 `tools/development-orchestrator` 執行 `python3 -B -m unittest -v control_plane.tests.test_supervisor_tick.PersistedTickProgressTests.<測試名>`。

| 驗收或觸發情境 | 命令或依據 | 修正前 → 試合併結果 | 驗證界線 |
| --- | --- | --- | --- |
| 找出父卡阻塞 | `$app/test_merchant_{connection,rules,settings}.py $app/test_http_entrypoint.py $app/test_recovery_operations.py` | 基線與父卡各 185 過、23 敗，退出 1 → 209 過，退出 0 | 走正式 HTTP 應用，登入與資料庫為測試替身 |
| 其他共用登入測試 | `$app/test_{store_selection,workspace}.py` | 試合併 78 過，退出 0 | 僅跑修正後回歸 |
| #654 試合時活躍數為 0 | `test_trim_worker_history_keeps_active_lease_under_small_cap_and_cooldowns` | 各獨立執行 12 次。#654 有 2 次退出 1（`0 != 1`）、10 次退出 0 → 試合併 12 次均退出 0 | 重現偶發失敗，未重跑整套派工器 |
| #654 報告過期 | `test_failure_signal_reassignment_waits_for_provider_report` | #654 選 Claude，預期 Gemini，退出 1 → 選 Gemini，退出 0 | 隔離派工測試，未更換真實任務負責人 |
| F1 缺少通知 | `$src/test_ragflow_sync_unit.py -k requires_index_change_before_transaction_or_io` | 只將父卡此測試檔放入基線副本，2 敗，退出 1 → 2 過，退出 0 | 兩次各排除 57 項 |
| F1 受管入口與題庫 | `$app/test_onboarding_question_bank_wiring.py tests/full_v1/onboarding/test_question_bank*.py $src/test_question_bank.py` | 試合併 146 過，退出 0 | 合成來源與假模型。未跑 PostgreSQL、瀏覽器、真實模型、RAGFlow 或部署 |
| 僅交付解阻文件及提交證據 | `git diff --check`、`python3 scripts/validate_repository.py`、`python3 scripts/check_secret_hygiene.py` | 檢查點 `c1f8c527` 三項均退出 0。最終提交、遠端分支、PR 及同版快速檢查見本卡交審紀錄 | 獨審、完整 CI 與合併由候選流程記錄 |
| 父卡下一步 | release `429b86e6` 的 `TaskBoardCommandExecutor._guard_worker_command` 與 `ai_status.py::unblock_parent_resolution_fields` | 跨卡 `note` 退出 1，回覆 `Dispatched worker cannot mutate a different task`。以兩卡的 `show` 結果在記憶體呼叫後者，預設回傳 `todo` 及通用合併摘要。分別帶入保留阻塞和接回參數，狀態、等待者與文字核對均退出 0 | 本卡交審不會寫入父卡，須由 Supervisor 在合併流程帶入下方文字 |

**本卡的檢查範圍**　檢查點 `c1f8c527` 執行 `python3 scripts/ci_select_tests.py --base e391ed11 --head HEAD`，退出 0，選出 68 個檔案，包含全部三個失敗檔。確認本卡無 PR、候選或執行中檢查後，以普通合併同步 `origin/dev`。在 `2dd18d55` 合跑上表前兩列的七檔，287 項通過，退出 0。此結果與試合併的 209 和 78 項重疊。

## PARENT_NEXT

請 Supervisor 重讀父卡。若仍為 08:33 UTC 的原阻塞，三檔放行條件已在 `ec27e74d` 滿足。若出現新阻塞，合併本卡前須保留 `resolved_parent_status=blocked`、最新的 `resolved_parent_waiting_for` 與 `resolved_parent_next`。若父卡已復工，保留其新進度。

原阻塞仍在時，請 Supervisor 在合併交易帶入 `PARENT_STATUS=todo` 和以下 `PARENT_NEXT`，或事先把兩者存入本卡 `resolved_parent_status` 和 `resolved_parent_next`。`transition_after_merge` 呼叫 `apply_unblock_parent_resolution` 後，確認父卡 `next` 已更新、`waiting_for` 已清除，且本卡已記錄 `resolved_parent_at`。

> #649 已在 `dev` 的 `ec27e74d` 帶入 #654 三檔修正，無須再等。Claude 接回 #650，在 `claude/fv1-onboard-auto-question-bank-20261226` 的原工作樹執行 `git fetch origin`，核對遠端分支、PR head、候選與 CI。若仍為未鎖定的 `78b888a8`，以 `git merge origin/dev` 納入商家測試時鐘修正，重跑 `specs/full_v1/source_context/question-bank.md` §9 的導入、來源、應用與量測回歸。普通推送後核對本機、遠端和 PR head，待該版快速檢查成功，以新 SHA 交 Antigravity2 獨審。保留 #650 原歷史，不重跑缺少修正的舊版。
