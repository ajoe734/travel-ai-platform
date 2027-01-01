# 母卡 `VOICE-E2E-TRAVEL-01` 更換驗收候選準備報告

任務 `VOICE-E2E-TRAVEL-01-DEV-69`（歷史基準 `a4ef2b2bacd9196437f546ce1ab361eee94d44e3`）與 `VOICE-E2E-TRAVEL-01-DEV-72`（現行 `dev` 基準 `7cbc4c32ba2b6246d8d5ae71306a0d915e2ca673`，PR #669），母卡 `VOICE-E2E-TRAVEL-01`。本報告核對 6 項直接前置依賴與 8 項上游依賴（共 14 項）均已合併入 `origin/dev`，整理新基準同版 `push/dev` 完整 CI（`repository-validation.yml` + `workbench-browser.yml`）、DEV-69 缺陷群組在新基準的複驗結果、同一受管入口雙角色流程與舊路徑刪改證據、**修正兩個驗證器誤用同檔的清單契約**、手機實測包現況，以及母卡審查者 `Claude2` 本人決定是否 `reopen` 與母卡 owner `Claude` 重建候選／七項重新收證清單。

> [!IMPORTANT]
> **授權與驗收界線**
> - 使用者 2026-12-26 看過待決清單後回覆「我都同意」，清單第 1 項同意將 `VOICE-E2E-TRAVEL-01` 的固定候選由 `867d35bb051211f51088048266e9557c6a30ea83` 更換為現行 `dev` 版本，並重收七項正式驗收。2026-12-27 使用者進一步要求同一路徑完成工作，先核對全部依賴已合併及新基準 CI，只更新現有 `candidate-refresh` 說明，不加腳本、第二份流程或替代驗收器。
> - 這項同意**不包含**任何一項驗收通過、門檻數值核定、正式發布、公開部署或付費。
> - **新的正式驗收版本是母卡新 PR 的 merge SHA（`NEW_MERGE_SHA`）**，不是 `7cbc4c32`、`a4ef2b2b` 也不是任何預演 SHA。
> - `DEV-69` 與 `DEV-72` 作者（`Antigravity`）**沒有**對母卡 `VOICE-E2E-TRAVEL-01` 執行 `reopen`、`start` 或 `record-acceptance`，也沒有切換身分代簽；`reopen` 僅得由母卡當時指派的審查者本人（目前 `Claude2`）依 DEV-69 §5 決定並以原生紀錄執行。
> - **沒有登錄任何正式驗收**；本頁所引用的 CI、資料庫與 Playwright 測試皆為合成資料／拋棄式 PostgreSQL 16／瀏覽器引擎模擬，**不是**真實電話、真實渠道、實機或正式環境證據。

---

## 1. 基準版本、前置依賴合併與同版 CI

### 1.1 版本基準與同版 `push/dev` 完整 CI（不拿分支結果替代）

| 角色 | 完整 SHA / 來源 |
| --- | --- |
| 原母卡固定候選（`candidate_sha`） | `8bef10d9a4e75c0fb0530051f141673f3eb0b48b`（PR #471，branch `claude/voice-e2e-travel-01`） |
| 原母卡固定驗收版（`merge_sha`） | `867d35bb051211f51088048266e9557c6a30ea83` |
| DEV-69 歷史 `dev` 基準 | `a4ef2b2bacd9196437f546ce1ab361eee94d44e3`（PR #527，[push run 51956741896](https://github.com/ajoe734/travel-ai-platform/actions/runs/51956741896) attempt 1：`validate` `160640675928` = `7507 passed`、`db-repository-tests` `160640676304` = `1509 passed`、`db-migration-lifecycle` `160640676183` = `success`） |
| **DEV-72 新基準 `origin/dev` HEAD** | **`7cbc4c32ba2b6246d8d5ae71306a0d915e2ca673`**（PR #669 `FV1-RETIRE-DUPLICATES`） |
| **新基準同版 `repository-validation.yml`** | **[push run 53183567874](https://github.com/ajoe734/travel-ai-platform/actions/runs/53183567874) attempt 1**（`event: push`、`head_branch: dev`、`head_sha: 7cbc4c32...`，三項皆 `success`） |
| **新基準同版 `workbench-browser.yml`** | **[push run 53183567899](https://github.com/ajoe734/travel-ai-platform/actions/runs/53183567899) attempt 1**（`event: push`、`head_branch: dev`、`head_sha: 7cbc4c32...`，兩項皆 `success`） |

| Workflow / Run | Job | Job ID | 結果 | 原始日誌 SHA-256 |
| --- | --- | --- | --- | --- |
| `repository-validation.yml` (`53183567874`/1) | `validate` | `164692578471` | `10728 passed, 1916 warnings`（1016.93s，無失敗／略過） | `3629c299fe4fb35307b528d1c64e73140b19594c735a0551dabc17f281413833` |
| `repository-validation.yml` (`53183567874`/1) | `db-repository-tests` | `164692578494` | `1881 passed, 742 warnings`（1108.13s，無失敗／略過） | `08de8e17970ad94a61cc3a41eb1ad9004a4514f07ad101e0396614bd5b2a1959` |
| `repository-validation.yml` (`53183567874`/1) | `db-migration-lifecycle` | `164692578108` | `success` | `6f8269fbdb1f261821f46ed60b45e8c4aa8ceeddc9fc62ad2c784d53ddf8a0d0` |
| `workbench-browser.yml` (`53183567899`/1) | `workbench-browser` | `164692578923` | `必要 63，通過 63，失敗 0，不穩定 0，略過 0`（三引擎各 21 例） | `7d1e5f8bb792fb7d45a2e8d875f0afdafec353145e3bd1d43623873ddda4f983` |
| `workbench-browser.yml` (`53183567899`/1) | `workbench-api-browser` | `164692578619` | `必要 102，通過 102，失敗 0，不穩定 0，略過 0`（三引擎桌面＋觸控） | `c98cd069d71f64a2bf460093e15e766cfeea412d5aedf233a5ea02d25573df2f` |

> 上述結果均取自 `dev` push 觸發之同版 run，未使用 PR #669 或其他分支 CI 結果替代。

### 1.2 前置依賴與所有上游合併核對（對準 `origin/dev@7cbc4c32`）

以 `ai-status.sh show` 遞迴展開 DEV-72 的 6 項直接依賴與所有上游，並逐筆執行 `git merge-base --is-ancestor <merge_sha> 7cbc4c32ba2b6246d8d5ae71306a0d915e2ca673`（14/14 退出碼皆為 `0`）：

| 層級 | 任務 ID | 狀態 | PR | `merge_sha` | `is-ancestor 7cbc4c32` |
| --- | --- | --- | --- | --- | --- |
| 直接依賴 | `VOICE-E2E-TRAVEL-01-DEV-70` | `done` | [#539](https://github.com/ajoe734/travel-ai-platform/pull/539) | `01b07f6a52da7f982734ffcf96174f8f77b684fc` | `True`（exit 0） |
| 直接依賴 | `VOICE-E2E-TRAVEL-01-DEV-71` | `done` | [#544](https://github.com/ajoe734/travel-ai-platform/pull/544) | `288ae60eb2a359e6c080bb766a22302fbf2acdcf` | `True`（exit 0） |
| 直接依賴 | `FV1-ONBOARD-DYNAMIC-VERTICAL-20261226` | `done` | [#538](https://github.com/ajoe734/travel-ai-platform/pull/538) | `8f7fbffade90bc0c053c2eb570c1b0ef26b586ca` | `True`（exit 0） |
| 直接依賴 | `FV1-ONBOARD-AUTO-QUESTION-BANK-20261226` | `done` | [#650](https://github.com/ajoe734/travel-ai-platform/pull/650) | `af662799028ecb242c923e4c7868bc9f2d4e5fc7` | `True`（exit 0） |
| 直接依賴 | `FV1-RAG-ANSWER-QUALITY` | `done` | [#645](https://github.com/ajoe734/travel-ai-platform/pull/645) | `6d7694bb2e937943adb13406221efd7109516439` | `True`（exit 0） |
| 直接依賴 | `FV1-RETIRE-DUPLICATES` | `done` | [#669](https://github.com/ajoe734/travel-ai-platform/pull/669) | `7cbc4c32ba2b6246d8d5ae71306a0d915e2ca673` | `True`（exit 0） |
| 上游（題庫） | `FV1-ONBOARD-AUTO-QUESTION-BANK-20261226-DEV-2` | `done` | [#541](https://github.com/ajoe734/travel-ai-platform/pull/541) | `3990ad2bfe92309fa078cab3aaa0bf1f3f6446d0` | `True`（exit 0） |
| 上游（RAG） | `VOICE-E2E-TRAVEL-01-DEV-59` | `done` | [#516](https://github.com/ajoe734/travel-ai-platform/pull/516) | `29c31f5e4da2ae1ee18c871fd405d738ac15eb76` | `True`（exit 0） |
| 上游（單一入口） | `FV1-APP-SINGLE-ENTRY` | `done` | [#572](https://github.com/ajoe734/travel-ai-platform/pull/572) | `f1ac416961687d97493a1a465eb4fb414e779b3c` | `True`（exit 0） |
| 上游（工作台） | `FV1-UI-WORKSPACE` | `done` | [#598](https://github.com/ajoe734/travel-ai-platform/pull/598) | `ff356dc5d52c628bb60c3764359da076b8148916` | `True`（exit 0） |
| 上游（內容） | `FV1-UI-THREAD-CONTENT` | `done` | [#603](https://github.com/ajoe734/travel-ai-platform/pull/603) | `a1fc3386ee4cc5bc6ccedbbd7be777eedd6a4581` | `True`（exit 0） |
| 上游（旅客） | `FV1-UI-TRAVELER` | `done` | [#612](https://github.com/ajoe734/travel-ai-platform/pull/612) | `6cff4f823baeb42827cf780171e77cc8839a7ba9` | `True`（exit 0） |
| 上游（商家） | `FV1-UI-MERCHANT` | `done` | [#667](https://github.com/ajoe734/travel-ai-platform/pull/667) | `0b5cb68c312113194c2b42d1f6dd64eed54b30b5` | `True`（exit 0） |
| 上游（營運） | `FV1-UI-OPERATIONS` | `done` | [#668](https://github.com/ajoe734/travel-ai-platform/pull/668) | `9ffb51b84dd112402f21757bab71b68cac963153` | `True`（exit 0） |

> 注：`FV1-RAG-ANSWER-QUALITY` 在看板上 `merge_reachability` 為 `unknown`，但本機實跑 `git merge-base --is-ancestor 6d7694bb2e937943adb13406221efd7109516439 7cbc4c32ba2b6246d8d5ae71306a0d915e2ca673` 退出碼為 `0`，已確實併入 `origin/dev@7cbc4c32`；舊開啟草稿 PR #565（`claude/fv1-rag-answer-quality`）非已合併基準，合併版為 #645。

另外：`scripts/verify_travel_voice.py` 讀取候選基準已確認：
- `voice_gate_in("867d35bb051211f51088048266e9557c6a30ea83") == False`
- `voice_gate_in("a4ef2b2bacd9196437f546ce1ab361eee94d44e3") == True`
- `voice_gate_in("7cbc4c32ba2b6246d8d5ae71306a0d915e2ca673") == True`
- `candidate_baseline("a4ef2b2bacd9196437f546ce1ab361eee94d44e3")`（DEV-69 歷史基準）：`migration='0017_conversation_content'`、`engine_release='v1.1.0'`、`engine_image_digest='sha256:98de5858713e8194747a555876b4eaceb66af961f21926fe510948bcb325e1fc'`
- `candidate_baseline("7cbc4c32ba2b6246d8d5ae71306a0d915e2ca673")`（DEV-72 新基準）：`migration='0018_conversation_consent_issuer'`、`engine_release='v1.1.0'`、`engine_image_digest='sha256:98de5858713e8194747a555876b4eaceb66af961f21926fe510948bcb325e1fc'`

---

## 2. 固定版缺陷在新基準 `7cbc4c32` 的複驗與單一受管入口核對

### 2.1 DEV-69 缺陷群組在新基準 `7cbc4c32` 的修正 Commit 與通過回歸測試

對照[固定版 `867d35bb` 逐列證據與缺陷清單](../release-867d35bb/README.md)，所有四組缺陷的修正均已合併於 `a4ef2b2b`（歷史 push run `51956741896`）及現行 `7cbc4c32ba2b6246d8d5ae71306a0d915e2ca673` 歷史內，並在新基準同版 `push/dev` run `53183567874` 與 `53183567899` 全數通過對應回歸測試：

| 缺陷群組（`867d35bb` 反例） | 修正 Commit（皆在 `a4ef2b2b` 與 `7cbc4c32` 內） | `7cbc4c32`（run `53183567874`／`53183567899`）通過的回歸測試 |
| --- | --- | --- |
| **語音停寫無效**（停寫期間仍受理新提案並送達供應商 1 次） | `bd37b5c6bde510d9ca4c3f64fe642fdae83daa0e`（#475 `DEV-FIX-2F105EA692F92339`）<br>另含驗收檢核 `b9bc53bd48ea5fc6c3e932079746aea151a9383d`（#476 DEV-29）、`7c0584c64af9895b80c423395ebb897d883a8de8`（#478 DEV-30） | `test_travel_voice_candidate_regressions.py::probe_stopped_voice_refuses_new_proposal`（`stopped='CanaryClosed'`, `sent_while_stopped=0`, `sent=1`, `receipt='SUCCEEDED'`, `lookups=1`, `rows=[1, 1]`）<br>`tests/db/full_v1_voice/test_travel_gateway_pg.py`（**22/22 passed**；`a4ef2b2b` 時為 21/21）<br>`voice_gate_in(7cbc4c32) == True` |
| **先掛斷後收到轉接失敗無法入帳、回退長期 `BLOCKED`** | `07c1b2011f652182ba7fb414c7783ba3a1d70a41`（#479 `DEV-FIX-DE5EEA8BEB3D1F41`）<br>另含再啟用演練 `7400d4e29477fc6509509f825a20bbef73f1c1f3`（#514 DEV-58） | `test_travel_voice_candidate_regressions.py::probe_transfer_failure_after_hangup`（`reports=['FAILED', 'FAILED']`, `transfer='FAILED'`, `followups=1`, `unresolved=0`, `rollback='ROLLBACK_READY'`）<br>`tests/db/full_v1_voice/test_transfer_after_close.py`（**16/16 passed**）<br>`tests/db/full_v1_recovery/test_canary_thread_gate.py`（**9/9 passed**） |
| **改需求後舊報價仍可確認、核准、詢價與派送**（訂位／旅行社組合／語音） | `10a28bf6ab9186890a0600bef825e055356f8643`（#505 DEV-53，訂位）<br>`541bb21d7ce5d81001b1071ba74e2a5a0144d1ca`（#506 DEV-54，組合與語音） | `test_travel_voice_candidate_regressions.py` 的 `probe_*` 全過（`probe_old_booking_quote_never_reaches_supplier`: `confirm=409, consents=0, supplier_writes=0`；`probe_package_requested_before_revision`: `work='CANCELLED', decisions=[], confirm=None, inquiries=0`；`probe_package_confirmed_before_revision`: `inquiries=0`；`probe_old_quote_confirmed_by_new_voice_turn`: `confirmed=False, consents=0, booked=0`；`probe_gateway_proposal_with_old_quote`: `accepted=False, refusal='unverified booking confirmation'`）<br>`tests/db/full_v1_booking/test_demand_revision.py`（**27/27 passed**）<br>`tests/db/full_v1_agency/test_package_demand_revision.py`（**30/30 passed**；`a4ef2b2b` 時為 27/27）<br>`tests/db/full_v1_voice/test_booking_confirmation.py`（**16/16 passed**） |
| **工作台中斷、誤登出、租約衝突、鍵盤焦點與窄螢幕觸控缺陷**（7 項反例） | `560fec9f817102568168ac6cd94e6e1ad9c0b742`（#504 DEV-52）<br>`3f1ff14d37a08605046ae3b3f09ade5a238012db`（#517 DEV-60）<br>`8b1da152784dc50cc722f85ad99254063d0dad46`（#518 DEV-61）<br>`f0be4d99666a7e1fe8ea3f2c9ce23877144c2836`（#519 DEV-62）<br>`4ed354e3f727a912db01eee615df98748397363e`（#520 DEV-63）<br>`32bdeb0fe8e3dd71d085df2a8d73ca75feaa1fb2`（#521 DEV-64）<br>`18d894d3606e757fefe86289748ccd96cdf9c959`（#522 DEV-65）<br>`de08e28341cf79f6bce8951ed937b5c4ecc16d34`（#523 DEV-66）<br>另含回歸工具強化 `9d8a74d0eaaca2919129d7888ace513ac899575a`（#524 DEV-67）、`4c0d28759ec45d5d6263bcd661a65cd63ac8b222`（#525 DEV-68） | `tests/full_v1/acceptance/test_travel_voice_candidate_regressions.py`（`test_workbench_counterexamples[fixed]` 在 `867d35bb` 重現 Node DOM `65/89` 失敗 24 項與 timeline `20/31` 失敗 11 項；`[current]` 在 `7cbc4c32` Node DOM **89/89**、timeline **31/31** 全數通過，hosted `validate` 與本機複驗均通過）<br>`tests/db/full_v1_acceptance/test_transfer_attempt_http.py`（**21/21 passed**）<br>`7cbc4c32` 同版 `workbench-browser.yml` [run 53183567899](https://github.com/ajoe734/travel-ai-platform/actions/runs/53183567899)：`workbench-browser` **63/63 passed**、`workbench-api-browser` **102/102 passed**（三引擎桌面＋觸控，零失敗／不穩定／略過；僅為瀏覽器模擬，母卡新候選 PR 仍須重跑同版工作流程） |

> 註：DEV-69 時 `clients/full_v1/` 與 `de08e283` 逐位元組相同（瀏覽器模擬 run `51901869939` 為當時歷史紀錄）；`DEV-71`、`FV1-UI-WORKSPACE`、`FV1-UI-THREAD-CONTENT`、`FV1-UI-TRAVELER`、`FV1-UI-MERCHANT`、`FV1-UI-OPERATIONS`、`FV1-RETIRE-DUPLICATES` 已更新 `clients/full_v1/`，新基準 `7cbc4c32` 已具同版 `workbench-browser.yml` run `53183567899`。

### 2.2 同一受管入口雙角色流程、舊路徑刪改證據與 UI-01～23／J-01～16 核對

詳見權威追蹤文件 [docs/ux/unified-conversation/interaction-evidence.md](../../../ux/unified-conversation/interaction-evidence.md)（隨 `FV1-RETIRE-DUPLICATES` PR #669 併入 `7cbc4c32`）：

- **同一受管入口雙角色流程**：
  - 後端唯一組裝入口：`create_application(...)`（`services/application/http.py`），離線工作區統一由 `OfflineWorkspace`（`services/application/channels.py`）經 `mock_workspace=` 注入，受管追蹤統一走 `ThreadRuntime.work_trace`。
  - 前端唯一網路適配器：`clients/full_v1/application.mjs::application(fetchSession)`，以 `groups` 白名單與 `X-Store-Snapshot` 守門，不接受假領域注入。
  - **旅客端**（`FV1-UI-TRAVELER` #612）：`workspace/verify`、`traveler`（`accept`/`payment-handoff`/`payment-return`）、`travelerWork`（`human`/`ask`/`correct`/`attach`/`resume`/`reopen`）與 `travelerContent`。
  - **商家端**（`FV1-UI-WORKSPACE` #598、`FV1-UI-THREAD-CONTENT` #603、`VOICE-E2E-TRAVEL-01-DEV-71` #544、`FV1-UI-MERCHANT` #667、`FV1-UI-OPERATIONS` #668）：`thread`（含正文／逐字稿／受控錄音狀態）、`work`／`decision`（必要處理事項、訂位與退款決定、改善觀察）、`onboarding`（內建／自訂／多業態、受管來源知識、限期補充與題庫補問）、`connection`、`settings`、`rules`、`metrics`、`support`（受控維運與一次性支援票）。
- **舊路徑刪改證據（`FV1-RETIRE-DUPLICATES` #669，`7cbc4c32`）**：
  - 已刪除：`services/application/journey.py::Journey`、`Application._journey`、`create_application(journey=, booking=, refunds=)`、`SameOriginWorkbenchWSGI` 與可偽造 `env=` 參數、`services/conversations/text.py` 重複分支與間接匯入、`clients/full_v1/` 的 `domains`／`domainFor`／`resolved_key`／`consent`／`synthetic_intake`／`Interaction.remember()`／`recheck-verify`、十組舊假／無畫面群組（`quote`、`package`、`conversation`、`voice`、`aftercare`、`knowledge`、`source`、`relationships`、`plan`、`outcomes`）及四個零呼叫動作（`work.verify`、`work.report`、`decision.clarify`、`decision.alternative`）。
  - `tests/full_v1/integration/session.mjs` 已遷至 `GET /v1/workbench/works/{id}/status`；`tests/full_v1_interaction/interaction.test.mjs` 移除假 domain 注入並改走正式 HTTP 路徑。
- **UI-01～23／J-01～16 現況與已知缺口（任何缺口均回其唯一實作卡處理，不派平行入口）**：
  - `UI-01～23` 與 `J-01～16` 逐列對照見 [interaction-evidence.md](../../../ux/unified-conversation/interaction-evidence.md#ui-0123-對照)；目前已完成單元／DOM／WSGI 與 `7cbc4c32` 瀏覽器模擬（`53183567899`），`J-09` 雙角色瀏覽器流程僅涵蓋單項（尚未含完整四供應商組合），`UI-22` 瀏覽器未單獨覆蓋變體（如 `notification.send` 失敗補送、`source: null`、`checked_at: null`）暫由 WSGI→Node 與單元測試覆蓋。
  - **已識別待回原路徑處理之項目（不在 DEV-72 `write_scopes` 內，本卡未修改）**：
    1. `docs/sd/full-v1-interaction-contract.md` 仍留部分已刪介面描述（`FV1-RETIRE-DUPLICATES` 獨審已記為待另立文件卡追蹤）。
    2. `docs/verification/full-v1-evidence/cross-channel/scenarios.json` 第 34 行仍列未參數化 nodeid `tests/db/full_v1_conversations/test_text_channels_pg.py::test_text_human_claim_blocks_late_ai_and_return_rereads_case_and_retry_only_delivers_pg`，新基準已參數化為 `[DELIVERED]` 與 `[FAILED]`（兩者在 `164692578494` 皆 `PASSED`），須回原母卡／對應證據卡更新。
    3. `services/application/__main__.py` 暫留模組路徑以供 `tests/db/full_v1_booking/test_demand_revision.py:16` 匯入 `create_dev_application`。
    4. 外部舊入口退役仍缺逐租戶 `RUNTIME` 零流量與 `PENDING`／`UNKNOWN` 清零證據（留待母卡 `canary_recovery`）；Google 視覺設計成果與具名審查、實體手機／鍵盤（`V1-AT-047`、`V1-AT-060`）、真實渠道／金流與供應商帳號（`V1-AT-059`）、正式 RAGFlow 與 DRTS／SIP／WebRTC 仍全部待驗。

---

## 3. 可重跑的 72 列收證流程與 `a4ef2b2b` 預演收據

[scripts/full_v1_evidence.py](../../../../scripts/full_v1_evidence.py) 已新增嚴格附加的 `collect` 子命令（**不改動、不放寬**既有 `audit()`、`check_row()`、`read_receipt()`、`read_raw_receipt()`、`read_matrix()` 或位置參數 CLI）。

### 可重跑命令

**從 GitHub Actions 取得指定完整 SHA 的成功 run：**

```bash
python3 scripts/full_v1_evidence.py collect \
  --sha "$FULL_CANDIDATE_SHA" \
  --from-github \
  --run-id "$RUN_ID" \
  --run-attempt "$RUN_ATTEMPT" \
  --output-dir "$OUT_DIR"
# 預演時加 --rehearsal；若省略 --run-id，工具會選取該完整 SHA 最新成功的 push/dev run。
```

**離線由已下載的原始 `.log` 檔案重跑：**

```bash
python3 scripts/full_v1_evidence.py collect \
  --sha "$FULL_CANDIDATE_SHA" \
  --unit-log /path/to/validate.log --unit-job "$VALIDATE_JOB_ID" \
  --db-log /path/to/db-repository-tests.log --db-job "$DB_JOB_ID" \
  --run-id "$RUN_ID" --run-attempt "$RUN_ATTEMPT" \
  --output-dir "$OUT_DIR"
```

**不放寬檢查的保護：**
- 嚴格要求完整 40 碼小寫十六進位 SHA。
- 透過既有 `read_raw_receipt()` 驗證原始日誌 `actions/checkout` 的 `git log -1 --format=%H` 與 `--sha` 完全相符，否則退出碼 `2` 且不寫出 `rows.json`。
- 逐行保留所有命中目標案例的結果（**不去重、不濾除失敗／略過／重複行**）。
- `V1-AT-047`、`V1-AT-059`、`V1-AT-060` 強制保持 `external_pending`，合成案例即使 `PASSED` 也只記在 `collection-summary.json` 的 `synthetic_external_pending_cases`，絕不標為 `passed`。
- **禁止寫入不實 `observed`（退修【4】修正）**：
  - 非 `passed` 列（`failed`、`skipped`、`not_run`、`external_pending`）或模板原本非 `passed` 的列，一律輸出 `observed: ""`，**絕不沿用模板成功觀察**，並記入 `collection-summary.json` 的 `observed_not_reused`。
  - 逐列以 `git show` ＋ `ast.parse`／`ast.dump`（不含註解與行號，支援類別方法）比對模板來源 SHA（可透過 `--template-sha` 指定，或自動取模板唯一 40 碼 `candidate_sha`）與目標 `--sha` 的主案例函式；只要出現差異（`changed`）或無法比對（`uncomparable`，例如淺層 clone 缺提交、函式更名／刪除或模板缺一致 SHA），一律輸出 `observed: ""` 並在 `collection-summary.json` 的 `case_ast_comparison` 與 `observed_not_reused` 明列。未修改的 `audit()` 會以 `missing_observed` 阻擋該列直到人工核對重寫。
  - 離線測試若需指定測試用 Git 歷史根目錄，可使用 `--repo-root`。
- 輸出完成後立即回讀磁碟上的 `rows.json`，交由未修改的 `audit()` 嚴格核對並保存 `audit-report.json` 與 `collection-summary.json`。

### 本次 `a4ef2b2b` 預演收據（DEV-69 歷史預演，保留原檔不刪改，非正式驗收）

- 收據目錄：`docs/verification/full-v1-evidence/candidate-refresh/rehearsal-a4ef2b2b/`
  - [collection-summary.json](./rehearsal-a4ef2b2b/collection-summary.json)（`mode: "rehearsal"`、`not_formal_acceptance: true`）
  - [rows.json](./rehearsal-a4ef2b2b/rows.json)（72 列；`V1-AT-047`、`V1-AT-059`、`V1-AT-060` 的 `observed` 已留空不沿用模板文字）
  - [unit.json](./rehearsal-a4ef2b2b/unit.json) 與 [db.json](./rehearsal-a4ef2b2b/db.json)（含 `original_log_sha256`）
  - [audit-report.json](./rehearsal-a4ef2b2b/audit-report.json)（未修改 `audit()` 完整輸出）
- **DEV-69 預演執行結果**：
  - `collect` 退出碼：`1`（預期，因三項外部待驗未完成）
  - 未修改稽核 CLI `python3 scripts/full_v1_evidence.py a4ef2b2bacd9196437f546ce1ab361eee94d44e3 docs/verification/full-v1-evidence/candidate-refresh/rehearsal-a4ef2b2b/rows.json` 退出碼：`1`，`complete: false`
  - 統計：`passed: 69`、`failed: 0`、`skipped: 0`、`not_run: 0`、`external_pending: 3`、`errors: []`
  - 缺口僅三項：`V1-AT-047`、`V1-AT-059`、`V1-AT-060`
  - 跨渠道情境案例：`scenario_cases_checked: 31`、`scenario_failures: []`
  - 模板來源 SHA 與主案例函式 AST 比對：`541bb21d7ce5d81001b1071ba74e2a5a0144d1ca` → `a4ef2b2bacd9196437f546ce1ab361eee94d44e3` 為 `unchanged_count: 72`、`changed: []`、`uncomparable: []`；`observed_not_reused` 僅列 `V1-AT-047`、`V1-AT-059`、`V1-AT-060`（`non_passed_status:external_pending`）

### DEV-72 新基準 `7cbc4c32` 預演核對（輸出至暫存目錄，不新增第二份預演目錄，非正式驗收）

- 執行命令：`python3 scripts/full_v1_evidence.py collect --sha 7cbc4c32ba2b6246d8d5ae71306a0d915e2ca673 --from-github --run-id 53183567874 --run-attempt 1 --rehearsal --output-dir /tmp/dev72-rehearsal-7cbc4c32`（驗證完畢已清除暫存目錄；合成預演不可列正式通過）
- 退出碼：`1`（預期）；未修改稽核 CLI `python3 scripts/full_v1_evidence.py 7cbc4c32ba2b6246d8d5ae71306a0d915e2ca673 /tmp/dev72-rehearsal-7cbc4c32/rows.json` 退出碼：`1`，`complete: false`，`errors: []`
- 統計：`passed: 62`、`failed: 0`、`skipped: 0`、`not_run: 7`、`external_pending: 3`
- 模板 `541bb21d7ce5d81001b1071ba74e2a5a0144d1ca` → `7cbc4c32ba2b6246d8d5ae71306a0d915e2ca673` 主案例函式 AST 比對：`unchanged_count: 65`、`uncomparable: []`、**`changed` 7 列**（已強制清空 `observed` 並於稽核列 `missing_observed`，須在 `NEW_MERGE_SHA` 人工讀碼與重寫）：
  - `V1-AT-011`（`test_inbound_receipt.py::test_cross_channel_receipt_is_durable_deduped_and_rechecks_split`）
  - `V1-AT-020`（`test_application_journey.py::test_application_journey`）
  - `V1-AT-022`（`test_agency_process.py::test_reprice_and_promise_gates`）
  - `V1-AT-040`（`test_improvement_end_to_end.py::test_policy_covered_work_vs_commercial_decision_and_idempotency`）
  - `V1-AT-041`（`test_planning_and_review.py::test_effect_review_all_summary_states_and_attribution_limit`）
  - `V1-AT-057`（`test_inbox_schedule_and_obligations.py::test_schedule_revalidates_source_version_and_owner_and_already_sent`）
  - `UCV-AT-006`（`test_thread_http.py::test_voice_reschedule_timeout_then_line_worker[disconnect]`）
- 其餘 3 項缺口固定為 `external_pending`：`V1-AT-047`、`V1-AT-059`、`V1-AT-060`（`synthetic_external_pending_cases` 雖記 `PASSED`，絕不列正式通過）。
- `scenario_cases_checked: 31`、`scenario_failures` 1 筆：`tests/db/full_v1_conversations/test_text_channels_pg.py::test_text_human_claim_blocks_late_ai_and_return_rereads_case_and_retry_only_delivers_pg`（`outcomes: []`）。查核 `db-repository-tests` job `164692578494` 日誌，該測試在 `7cbc4c32` 已參數化為 `[DELIVERED]` 與 `[FAILED]` 且**兩者皆 `PASSED`**；`docs/verification/full-v1-evidence/cross-channel/scenarios.json` 不在 DEV-72 `write_scopes`，須回母卡／對應證據卡更新。

---

## 4. 手機實測包與隔離連線方案

> [!WARNING]
> **目前狀態：兩項本機隔離工程入口已補齊（僅綁 `127.0.0.1`），但尚未登錄任何實體手機／鍵盤實測證據，也尚未核准任何跨裝置私人連線方式。**
> - **缺口 1 與缺口 2 已由合併依賴補齊**：`VOICE-E2E-TRAVEL-01-DEV-70`（PR #539，`01b07f6a`）實作 `scripts/run_full_v1.py phone-acceptance`（`127.0.0.1` 固定埠同源工作台＋拋棄式 PG16＋預設 4 小時租約雙 Thread＋`--no-synthetic-login` 反例），並經 `FV1-RETIRE-DUPLICATES`（PR #669，`7cbc4c32`）移除舊 `SameOriginWorkbenchWSGI` 與 `env=` 參數，統一由 `create_same_origin_workbench_wsgi` 嚴格核對 `127.0.0.1`／`offline`／`MOCK`。
> - **必要處理事項與訂位／退款決定畫面已補齊**：`VOICE-E2E-TRAVEL-01-DEV-71`（PR #544，`288ae60e`）已於工作台加入手機可用的必要處理事項與訂位、退款決定畫面。
> - **仍待人工核准與實機執行**：實際讓實體手機連入隔離測試機前，須由人員依[隔離連線方案比較](../../phone-acceptance/isolated-connection-options.md)核准私人連線並明確理解「注入合成登入後凡能連到該網址者皆等同已登入」之信任邊界；Playwright 與模擬器結果不可認列實機。

- **逐步實測包（繁體中文）**：[docs/verification/phone-acceptance/README.md](../../phone-acceptance/README.md)
  - 執行前須備妥兩筆獨立測試 Thread（`THREAD_MOBILE_ID`、`THREAD_KEYBOARD_ID`，或由負責人於第二部分前重置重建），**兩筆租約 `expires_at` 均須涵蓋整段實測時間**（到期後 `lease_active=false` 不能接手、回覆或交還），並明確寫出 **PBX 轉接結果由測試環境負責人送入**（`RINGING`／`BRIDGED_CONNECTED`／`FAILED_NO_AGENT`；`FAILED` 是畫面查核後的狀態），以及**蘋果裝置（macOS／iOS）Safari 鍵盤前置設定與 iPhone Safari 頁面縮放方式**（`thread-workbench.html` 使用 `rem` 且未串接系統動態字級，不可只調系統字體；iPhone／iPad 開啟「全面鍵盤操控」時按鈕啟用改按空白鍵）。
  - 第一部分 **A01–A40**：只用一支實體手機可完成；表前已明定「單一動作定義」，將錄影啟停、下拉展開與選取、確認與送出、通知／等待／重新查核、調整縮放／回到頁面／捲動檢視全數拆開並各附預期畫面。
  - 第二部分 **B01–B41**：需實體鍵盤／第二裝置；表前已明定「單一動作定義」與 iPhone／iPad 空白鍵啟用提醒，逐列標明起點焦點與 `Tab`／`Shift+Tab` 方向並嚴格對齊 [thread-workbench.mjs](../../../../clients/full_v1/thread-workbench.mjs) DOM 順序（修正 B26 `Shift+Tab` 兩次、B23 原位直接按 `Enter`、B27 依畫面是否看得到「送出轉接」決定 9 次或 7 次並確認焦點在「返回」才按、B30 `Shift+Tab` 一次、B41 純鍵盤操作；桌面寬度約 `1280px` 基準 `200%`／`400%` 縮放與無音訊狀態判讀）。
  - 第三部分：兩項前置確認、雙 Thread 與租約期限、PBX 送入紀錄、蘋果裝置鍵盤前置確認、機型／系統／瀏覽器／截圖 `S01..S13`（含 `S10a`/`S10b`）、`K01..K06`（含 `K03a`/`K03b`）／錄影 `V01..V02` 必回傳清單與去識別收據範本。
- **隔離連線方案比較**：[docs/verification/phone-acceptance/isolated-connection-options.md](../../phone-acceptance/isolated-connection-options.md)
  - 依「反代注入合成登入後凡連入者等同已登入」寫明方案 A（Tailscale + `tailscale serve`）、B（獨享熱點 + Caddy/mkcert）、C（Cloudflare Tunnel + Access）、D（GCP LB + IAP）四方案的費用、暴露範圍、**第二裝置如何連入**與雙端關閉／CA 移除方式。
  - **前置補齊後建議採用方案 A（Tailscale 私有網狀 VPN + `tailscale serve` + 本機反代注入合成登入；ACL 鎖定指定測試手機節點，第二部分採選項 A1 於測試機本機操作，或選項 A2 僅多加單一指定第二測試裝置節點）**。
  - **本卡沒有部署、沒有啟動伺服器、沒有開隧道、沒有公開任何網址、也沒有產生費用。**

---

## 5. 審查者（`Claude2`）核對與母卡 `reopen` 操作指引

### 5.1 審查者核對項（DEV-72）

1. 確認本報告第 1.2 節的 6 項直接依賴與 8 項上游依賴（共 14 項）均為 `done` 且 `merge_sha` 全數已併入 `origin/dev@7cbc4c32ba2b6246d8d5ae71306a0d915e2ca673`。
2. 確認新基準 `7cbc4c32` 的兩條 `push/dev` 完整 CI（`repository-validation.yml` run `53183567874`、`workbench-browser.yml` run `53183567899`）五項工作全數 `success`，未使用分支結果替代，且 DEV-69 四組缺陷回歸仍通過。
3. 確認第 6.2 節已明確區分 `full_v1_evidence.py`（72 列）與 `verify_travel_voice.py`（19 列主清單＋同目錄 `v1.json`/`ucv.json`），舊指令誤用已重現 `invalid_rows` 60 及缺七鍵，且無新增腳本、第二份流程或替代驗收器。
4. 確認 `docs/verification/full-v1-evidence/candidate-refresh/rehearsal-a4ef2b2b/` 原檔未改動、沒有登錄任何正式驗收、沒有執行部署／撥號／發訊／交易／付費，且本報告第 5.3 節已忠實記錄母卡尚未執行 `reopen` 的原因與條件。

### 5.2 母卡 `reopen` 指令（僅由母卡審查者 `Claude2` 本人執行；若認為不應更換則不要執行）

> [!WARNING]
> **注意 `REVIEWED_SHA` 的值**：`ai_status.py` 的 `reopen` 會將 `REVIEWED_SHA` 與母卡的 `candidate_sha` 比對。
> `VOICE-E2E-TRAVEL-01` 目前的 `candidate_sha` 是 `8bef10d9a4e75c0fb0530051f141673f3eb0b48b`（`867d35bb051211f51088048266e9557c6a30ea83` 是 `merge_sha`）。若填入 `merge_sha` 會被 `ai_status.py` 拒絕。
> **現行派工器 CLI 路徑**：使用 `.artifacts/releases/active/` 符號連結（撰文當下指向 `orchestrator-db73f59972715767fcf06df127f334821e127b7a`），取代 DEV-69 當時的過時路徑 `orchestrator-a4ef2b2bacd9196437f546ce1ab361eee94d44e3`。

```bash
STATUS_CLI="/home/hsinping_hung_cctech_support_com/workspace/travel-ai-platform/.artifacts/releases/active/tools/development-orchestrator/bin/ai-status.sh"
AI_NAME=Claude2 \
REVIEWED_SHA="8bef10d9a4e75c0fb0530051f141673f3eb0b48b" \
"$STATUS_CLI" reopen VOICE-E2E-TRAVEL-01 \
"使用者 2026-12-26 同意更換母卡固定候選（自 867d35bb051211f51088048266e9557c6a30ea83 換成現行 dev 基準 7cbc4c32ba2b6246d8d5ae71306a0d915e2ca673 並重收七項正式驗收）；依據 VOICE-E2E-TRAVEL-01-DEV-69、DEV-72 與 docs/verification/full-v1-evidence/candidate-refresh/README.md。此同意不包含任何驗收通過、門檻數值、正式發布、公開部署或付費。"
```

若 `Claude2` 審查後認為不應更換候選，**不要執行上述 `reopen`**，改在原生紀錄寫明具體不執行原因與待補條件。

### 5.3 目前母卡 `reopen` 狀態（尚未執行原因與條件）

- **母卡現況**：`VOICE-E2E-TRAVEL-01` 目前仍為 `status: acceptance`、`owner: Claude`、`reviewer: Claude2`、`candidate_sha: 8bef10d9a4e75c0fb0530051f141673f3eb0b48b`、`merge_sha: 867d35bb051211f51088048266e9557c6a30ea83`、七項 `required_acceptance` 原樣保留、`acceptance_evidence: null`（未登錄任何正式驗收）。
- **尚未執行原因**：DEV-72 負責人 `Antigravity` 嚴格禁止代行 `reopen`、切換 `AI_NAME` 或寫入母卡狀態；依 DEV-69 §5，須由母卡當時指派的審查者本人（目前 `Claude2`）核對後決定是否執行。
- **後續條件**：`Claude2` 獨立審查本卡（DEV-72）候選並核對 `7cbc4c32` 同版 `push/dev` 完整 CI 後，由 `Claude2` 本人依 5.2 指令在母卡執行原生 `reopen` 使母卡回到 `in_progress`（或於原生紀錄明記不執行原因及待補條件），DEV-72 再只記錄原生收據與結果。

---

## 6. 母卡 Owner（`Claude`）建立新候選步驟與七項重新收證清單

### 6.1 建立新候選步驟（僅在 `Claude2` 完成 `reopen` 後進行）

1. 確認 `VOICE-E2E-TRAVEL-01` 狀態已回到 `in_progress`。
2. `AI_NAME=Claude "$STATUS_CLI" start VOICE-E2E-TRAVEL-01 "依使用者同意、DEV-69 與 DEV-72 準備新基準候選"`。
3. 從最新 `origin/dev` 建立新分支（或依分支策略在母卡分支 `git merge origin/dev` 同步到最新基準；**不得對已發布分支 rebase／force push**）。
4. 確認 `clients/full_v1/`、`services/`、`db/migrations/` 與必要驗收紀錄皆在同版；保留原版本 `8bef10d9`／`867d35bb`、歷史失敗與未驗紀錄，PR 說明新舊候選差異與待重收七項清單。
5. 提交並普通 push，開啟 PR 指向 `dev`。
6. 在**同一個候選 SHA** 上完成：
   - Hosted CI：`repository-validation.yml`（`validate`、`db-repository-tests`、`db-migration-lifecycle`）全綠
   - Hosted CI：`workbench-browser.yml`（Chromium／Firefox／WebKit 桌面與觸控全綠）
   - `Claude2` 獨立審查並 `approve`（`REVIEWED_SHA == CANDIDATE_SHA`）
7. 合併後記下實際產生的 **`NEW_MERGE_SHA`**。**此後的七項正式驗收與 `collect`／`verify_travel_voice.py` 一律對準 `NEW_MERGE_SHA`**（不可沿用 `867d35bb`、預演 `a4ef2b2b` 或基準 `7cbc4c32`）。

### 6.2 兩個驗證器的正確清單契約與七項重新收證清單（全部須對準 `NEW_MERGE_SHA` 重收）

> [!CAUTION]
> **修正 DEV-69 錯誤命令：兩個驗證器不可共用同一份 `rows.json`！**
> DEV-69 曾誤寫 `python3 scripts/verify_travel_voice.py "$NEW_MERGE_SHA" "$EVIDENCE_DIR/full-v1/rows.json"`。`full_v1_evidence.py` 讀的是 **72 列**清單（60 `V1-AT-001..060` + 12 `UCV-AT-001..012`）；`verify_travel_voice.py` 讀的是另一份 **19 列**主清單（12 `UCV-AT-001..012` + 7 正式驗收鍵）。把 72 列餵給 `verify_travel_voice.py` 必重現 `invalid_rows` 共 60 筆（`1..60`）、七項正式驗收鍵全報 `missing_id`、12 項 `UCV-AT` 全敗（實測見第 8 節）。

| 驗證器 | 清單路徑範例 | 必含列數與組成 | 同目錄引用與收據 | 退出碼語意 |
| --- | --- | --- | --- | --- |
| `scripts/full_v1_evidence.py` | `$EVIDENCE_DIR/full-v1/rows.json` | **72 列** = 60 `V1-AT-001..060` + 12 `UCV-AT-001..012` | `unit.json`、`db.json`（含 `original_log_sha256`、`run_id`、`run_attempt`、`job`） | `0` = 同版逐列齊備；`1` = 有缺件（含 `external_pending`／`missing_observed`）；`2` = 輸入無法解析 |
| `scripts/verify_travel_voice.py` | `$EVIDENCE_DIR/travel-voice/rows.json` | **19 列主清單** = 12 `UCV-AT-001..012` + 7 正式驗收鍵（`operational_acceptance_sha`、`real_channels`、`native_voice_media`、`ragflow_measurements`、`design_and_devices`、`release_matrix`、`canary_recovery`） | 每列各自一份 JSON 收據（`<id>.json`）；`release_matrix.json` 的 **`refs.v1`**（如 `"v1.json"`）與 **`refs.ucv`**（如 `"ucv.json"`）須指向**同目錄**兩份相對檔名，分別含 **60 列 V1** 與 **12 列 UCV** 及對應原收據（`v1` 可用共用 CI 原始 `.log`/`.txt` 或帶 `BINDING`＋`log`＋`original_log_sha256` 的 JSON 收據；`ucv` 須與主清單對應列的 `manifest_row_sha256` 及 `evidence` 完全相同），全部綁定**同一個 `NEW_MERGE_SHA`** | `0` = 實測申報結構齊備（**`external_acceptance` 仍為 `external_pending`**）；`1` = 缺件或模擬（`mode: "simulation"`）；`2` = 輸入無法解析或讀不到候選提交 |

#### 步驟 A：先跑 `scripts/full_v1_evidence.py`（72 列）

於乾淨的驗證工作樹確認 `tool_dirty: false`，**並確認本機 git 具備模板來源 SHA（預設 `541bb21d7ce5d81001b1071ba74e2a5a0144d1ca`）與 `NEW_MERGE_SHA` 的物件歷史**（若為淺層 clone，先執行 `git fetch --no-tags --depth=1 origin "$TEMPLATE_SHA" "$NEW_MERGE_SHA"` 以免主案例函式無法比對），重跑 72 列收證：

```bash
python3 scripts/full_v1_evidence.py collect \
  --sha "$NEW_MERGE_SHA" \
  --from-github \
  --run-id "$NEW_MERGE_RUN_ID" \
  --run-attempt "$NEW_MERGE_ATTEMPT" \
  --output-dir "$EVIDENCE_DIR/full-v1"
```

**比對主案例函式與重寫 `observed`（比照 [release-541bb21/README.md](../release-541bb21/README.md) 的 `V1-AT-058` 既有做法，不可略過）：**

1. 打開 `$EVIDENCE_DIR/full-v1/collection-summary.json`，逐一檢視：
   - `case_ast_comparison.changed`（模板來源 SHA 與 `NEW_MERGE_SHA` 之間主案例函式 AST 有變動的列；在 `7cbc4c32` 基準已確認有 7 列：`V1-AT-011`、`020`、`022`、`040`、`041`、`057`、`UCV-AT-006`）
   - `case_ast_comparison.uncomparable`（無法從 git 比對或函式更名／刪除的列）
   - `observed_not_reused`（所有因非 `passed`、AST 差異或無法比對而被強制清空 `observed` 的列）
2. 凡 `observed` 被清空的列（以及任何實際斷言已變更的 `passed` 列），必須人工開啟 `NEW_MERGE_SHA` 的測試程式碼與對應執行日誌，依實際行為與斷言**重寫 `rows.json` 該列 `observed`**；`failed`／`skipped`／`not_run`／`external_pending` 列不得保留模板成功觀察。
3. 重寫完成後，再執行未修改的稽核 CLI：

```bash
python3 scripts/full_v1_evidence.py "$NEW_MERGE_SHA" "$EVIDENCE_DIR/full-v1/rows.json"
```

確認沒有 `missing_observed` 或非預期缺口（缺外證須維持 `external_pending`）。

#### 步驟 B：另建 19 列主清單與同目錄 `v1.json`／`ucv.json`，再跑 `scripts/verify_travel_voice.py`

```bash
# $EVIDENCE_DIR/travel-voice/ 目錄須獨立包含：
#   rows.json                 (19 列：12 UCV-AT-001..012 + 7 正式驗收鍵，皆綁定 $NEW_MERGE_SHA)
#   <19 列各自 .json 收據>    (project 固定 travel-ai-platform，同一 tenant_id/environment/data_source/run_id)
#   v1.json                   (60 列 V1-AT-001..060；由 release_matrix.json 的 refs.v1 指向)
#   <60 列對應原收據>         (同目錄 .log/.txt 或 JSON 收據，含 047/059/060 外部證據欄位)
#   ucv.json                  (12 列 UCV-AT-001..012；由 release_matrix.json 的 refs.ucv 指向，沿用主清單 UCV 列與原收據)
python3 scripts/verify_travel_voice.py "$NEW_MERGE_SHA" "$EVIDENCE_DIR/travel-voice/rows.json"
```

> 若使用模擬來源驗證格式，退出碼固定為 `1` 且 `mode: "simulation"`；`external_acceptance` 在所有情境下固定為 `"external_pending"`，不可將合成預演列為正式通過。

#### 七項正式驗收核對清單（全部沿用 `VOICE-E2E-TRAVEL-01` 原卡，不另立發布入口）

- [ ] **`operational_acceptance_sha`**：固定並關聯 `NEW_MERGE_SHA` 對應的 migration（`0018_conversation_consent_issuer` 或合併當下最新）、DB、API、worker、UI、channel event、模型、provider/media（DRTS Gateway SHA）、RAGFlow 映像摘要、operation receipts、CI 與執行環境；缺檔、錯版、模擬冒充或漏案必須回報未通過。
- [ ] **`real_channels`**：取得測試租戶與帳號獨立書面授權後，逐操作（報價、訂位、改期、取消、退款查核、撤權、限流、部分成功）取得 LINE／Web／Email／適用 OTA、PMS、通知與金流權威測試環境收據；禁止真實客戶交易。
- [ ] **`native_voice_media`**：以固定 DRTS Gateway、Travel domain API、網站 WebRTC 與真實測試電話／SIP-PBX 完成持續對話、插話改口、工具回傳、斷線查回原收據、轉接無人／真人接通與交還、錄音告知／同意／撤權；拒收 fixture、`SIP_TEST`、ARI loopback 與他案結果。
- [ ] **`ragflow_measurements`**：固定 RAGFlow 映像與真實測試部署，以人工核定之十項門檻、人工標註多語多格式 holdout 實測品質／引用／拒答／衝突／跨租戶零洩漏／四項演練（更新、撤回、故障降級、備份復原）／延遲／成本與資源，並完成獨立採用審查。
- [ ] **`design_and_devices`**：讀取實際 Google 設計成果與審查紀錄（核准時才填 `accepted`），核對 UI-01～23 與 J-01～16，並依[手機實測包](../../phone-acceptance/README.md)補齊實體手機（`V1-AT-047`）、實體鍵盤／焦點／縮放／無音訊（`V1-AT-060`）與逐帳號授權（`V1-AT-059`）收據。
- [ ] **`release_matrix`**：以 `NEW_MERGE_SHA` 同版逐列重驗 F01–F12、旅行社與五類服務、60 列 V1-AT（`refs.v1`）、12 列 UCV-AT（`refs.ucv`）與 12 項 UCV-11 故障情境及四項負向結果，誠實標示層級（未執行／模擬／DB／供應商測試／正式使用）。
- [ ] **`canary_recovery`**：**前六項全數達標並另行取得人員授權後**，才依單一 tenant／channel 執行放量、監控、單一 owner、停寫（驗證 `rejected_operations > 0`、`dispatched_operations == 0`）、在途原鍵核對、回退／還原、**以新 `policy_version` 再啟用**，以及舊入口去留決策證據。缺真實來源如實列待驗，不擅自對外傳資料、部署或執行交易。

---

## 7. 交付品質與驗收對照（`AI_COLLABORATION_GUIDE.md` §0.7）

### 7.1 總體與驗收項對照

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| 已列出固定版缺陷在新基準的修正 commit 與通過的回歸測試 | 本文第 2 節；對照 `docs/verification/full-v1-evidence/release-867d35bb/README.md` | 固定版 `867d35bb`（`voice_gate_in=False`、run `51956741896` 雙版對照 17 項失敗重現）→ 新基準 `a4ef2b2b`（`voice_gate_in=True`、4 組缺陷修正 commit 全數在內、對應回歸全過） | GitHub Actions run `51956741896`（`validate` `160640675928` = 7507 passed、`db-repository-tests` `160640676304` = 1509 passed、`db-migration-lifecycle` `160640676183` = success） | 皆為合成資料／拋棄式 PG16／模擬；瀏覽器模擬最近一次在 `de08e283`（run `51901869939`），`clients/full_v1/` 未變更但新候選 PR 仍須重跑 |
| 72 列收證流程可對指定完整 SHA 重跑並附一次預演收據且沒有放寬檢查 | `scripts/full_v1_evidence.py`（`collect` 子命令與 AST／非 `passed` `observed` 保護）；`docs/verification/full-v1-evidence/candidate-refresh/rehearsal-a4ef2b2b/`；`tests/full_v1/acceptance/test_candidate_refresh_collect.py` | 原無可重跑 CLI → 候選 `2dcefd52` 新增 `collect`（無 `observed` 保護）→ 本輪修正非 `passed` 與 AST 差異／無法比對皆清空 `observed` 並明列；既有 `audit()` 等函式零刪改 | `python3 scripts/full_v1_evidence.py collect --sha a4ef2b2b... --from-github --run-id 51956741896 --run-attempt 1 --rehearsal`（exit 1：`69 passed`、`3 external_pending`、`unchanged_count: 72`、`changed: []`、`uncomparable: []`、`31/31 scenarios`）；未修改稽核 CLI exit 1 結果相同；`test_candidate_refresh_collect.py` 10/10 passed | 僅為預演，不含真實外部收據；不代表正式驗收通過 |
| 手機實測包逐步可照做並分開列出只用手機可完成與需要其他裝置的步驟 | `docs/verification/phone-acceptance/README.md`（對齊 `clients/full_v1/thread-workbench.html`、`thread-workbench.mjs`、`tests/full_v1_browser/api.spec.mjs`、`tests/full_v1_browser/api_server.py`、`services/conversations/timeline_projection.py`） | 候選 `2dcefd52` 合併多動作並含非肉眼判準 → `d70b340d` 仍殘留合併列、部分鍵盤順序不符且缺蘋果裝置設定與租約期限 → `e5b468ad` 拆為 **A01–A40**／**B01–B41**，惟獨審發現 B27 漏蓋轉接失敗回到 `ACTIVE`、PBX 輸入值誤寫 `FAILED`、iPhone 鍵盤設定名稱與空白鍵啟用鍵不符官方說明 → 本輪全數修正並補 A15 清除預填 `inbox` 與新版 iOS Safari 路徑（詳見 7.4） | B21–B28 雙結果（接通／失敗）走查、`python3 scripts/validate_repository.py`、`python3 scripts/check_secret_hygiene.py`、`git diff --check`（詳見 7.5） | 前置缺口 1、2 未補齊，目前不可執行；尚未在實體手機／鍵盤實測 |
| 手機連線方案列出費用與暴露範圍及關閉方式且沒有實際部署 | `docs/verification/phone-acceptance/isolated-connection-options.md`（對齊 `scripts/run_full_v1.py`、`services/application/__main__.py`、`services/application/http.py`、`tests/full_v1_browser/api.spec.mjs`、`api_server.py`） | 候選 `2dcefd52` 未揭露缺口 1、2 → `d70b340d` 僅放行手機而擋住第二裝置 → `e5b468ad` 補齊方案 A–D 第二裝置連入與雙端關閉驗證（獨審已核實消除，本輪未更動） | 前輪 `validate_repository.py` / `check_secret_hygiene.py` / `git diff --check` 已通過（詳見 7.5）；本輪未部署、未開隧道、未付費 | 費用為公開費率級距估算，非正式報價 |
| 母卡新候選步驟與七項重新收證清單完整 | 本文第 5、6 節（核對 `ai_status.py` `reopen`、母卡 `candidate_sha`/`merge_sha` 與 `release-541bb21/README.md` 的 AST 重寫步驟） | 候選 `2dcefd52` 缺 6.2 主案例比對與重寫 `observed` 步驟 → 已補齊於 6.2 | `python3 scripts/validate_repository.py`（exit 0） | 尚未執行母卡 `reopen` 與新候選建立 |
| Claude2 已依審查結論執行母卡 reopen 或寫明不執行的原因 | 不由作者執行 | `Claude2` 於 `2dcefd52`、`d70b340d`、`e5b468ad` 三輪獨審均明確寫明暫不執行 `reopen`，待本卡新候選修妥通過後再執行 | 見 `ai-status.sh show VOICE-E2E-TRAVEL-01-DEV-69`（`claude2-20261226T141737Z-28c09d22`、`claude2-20261226T143903Z-d723b49d`、`claude2-20261226T145403Z-28eea69d`） | 待本輪新候選獨審 |
| 同候選完成 CI 及獨立審查並保留正式驗收界線 | 本 PR #532 新候選與 `ai-status.sh handoff` | 候選 `2dcefd52` → `d70b340d` → `e5b468ad`（A 項、原 B 四點、Mac 設定、D 項與租約期限已核實消除）→ 本輪僅修兩份文件（`phone-acceptance/README.md` 與本報告）並完成雙結果走查與靜態回歸後重交審 | 本輪檢查與 diff 範圍見 7.5；前輪已核實結果保留於 7.5 | 新候選 hosted CI pending、獨審 pending、正式驗收未啟動 |

### 7.2 獨審退修（候選 `2dcefd523e13a02fed6b281d4b794c0fbedabded`，PR #532）逐項修復對照

| 退修項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| **【1】手機無法登入**（缺同源入口與 Bearer 標頭注入） | `clients/full_v1/thread-workbench.html:53`、`services/application/http.py`（`StaticSessionResolver`）、`tests/full_v1_browser/api.spec.mjs:66,175-180`、`scripts/run_full_v1.py`、`services/application/__main__.py`、`tests/full_v1_browser/api_server.py`；修改 `docs/verification/phone-acceptance/isolated-connection-options.md`、`docs/verification/phone-acceptance/README.md` | 舊版 A2／B2 預期直接登入工作台（實會停在 401「登入逾時」），且未揭露兩項缺口與注入後信任邊界 → 修正版於兩份文件頂部標示「不可執行」，寫明兩項缺口、由誰補、建議做法（隔離機本機反代注入合成登入）與「凡能連到該網址者皆等同已登入」，並重寫方案 A–D 暴露範圍（已於 `d70b340d` 獨審核實消除） | 文件內容核對與 `python3 scripts/validate_repository.py`（exit 0） | 兩項前置工程缺口尚未實作（本卡不改產品碼）；未部署、未開隧道、未付費 |
| **【2】第二部分接不下去**（共用單筆 Thread 與缺 PBX 分工） | `tests/full_v1_browser/api.spec.mjs`（`FLOW-01`）、`tests/full_v1_browser/api_server.py`（`Scenario(voice_case="second")`）；修改 `docs/verification/phone-acceptance/README.md` | 舊版僅要求一筆 `HUMAN_QUEUED` Thread，A9 轉接與 A10 交還後第二部分無法再接手或轉接，也未寫 PBX 結果來源 → 修正版要求 `THREAD_MOBILE_ID`、`THREAD_KEYBOARD_ID` 兩筆獨立 Thread（並附單筆重置備案），寫明 PBX 結果（`RINGING`／`BRIDGED_CONNECTED`／`FAILED`）由測試環境負責人於 A22／B18 前送入（已於 `d70b340d` 獨審核實消除；`e5b468ad` 改號為 A25–A27／B21–B23，並於本輪依 `api_server.py:246` `TransferState[state]` 將失敗輸入值更正為 `FAILED_NO_AGENT`，詳見 7.4） | 文件內容核對與 `python3 scripts/validate_repository.py`（exit 0） | 尚未在真實隔離環境或測試 PBX 實測 |
| **【3】不是每步一個動作**（含多動作合併列與 `scrollWidth` 判準） | 修改 `docs/verification/phone-acceptance/README.md` | 舊版 A2、A3、A5–A11、B2–B6 含多個動作並出現 `scrollWidth`／`aria-disabled`／`#19352f` → `d70b340d` 拆為 A01–A30 與 B01–B28 並移除非肉眼判準；**但該輪拆分仍殘留部分合併列，經 `d70b340d` 獨審列為【A】連續第二輪退修，已於 7.3 全數拆清為 A01–A40 與 B01–B41** | `grep -nE 'scrollWidth\|aria-disabled\|#19352f' docs/verification/phone-acceptance/README.md`（零命中）；`python3 scripts/validate_repository.py`（exit 0） | 尚未在實體手機與實體鍵盤實走 |
| **【4】`collect` 會寫入不實 `observed`**（非 `passed` 與未比對 AST） | 參照 `docs/verification/full-v1-evidence/release-541bb21/README.md`（`V1-AT-058`）；修改 `scripts/full_v1_evidence.py`（新增 `_parse_case_ast_from_git`、`compare_case_function_ast`，更新 `collect_evidence`、`collect_main`）、`tests/full_v1/acceptance/test_candidate_refresh_collect.py`、`rehearsal-a4ef2b2b/`、本文 3 與 6.2 | 舊版把 `V1-AT-004` 改 `FAILED` 仍沿用成功觀察 → 修正版對非 `passed`／模板非 `passed`／AST `changed`／AST `uncomparable` 一律清空 `observed` 並記入 `observed_not_reused` 與 `case_ast_comparison`，由未修改 `audit()` 以 `missing_observed` 阻擋；本文 6.2 補上比對與人工重寫步驟；`test_voice_gate_fixed_vs_dev_baseline` 補淺層 CI 抓取邏輯（已於 `d70b340d` 獨審核實消除，本輪未更動） | `test_candidate_refresh_collect.py` 10/10 passed（含 `V1-AT-004` FAILED、AST 變更、目標 SHA 無法比對、單一函式遺失四組實測）；`rehearsal-a4ef2b2b` 重跑 `unchanged_count: 72`、`047/059/060` 留空 | `test_cross_channel_knowledge.py` 本機缺 `psycopg`，留待 hosted CI |
| **順手修：第 7 節「待填入最終結果」** | 修改本文第 7 節 | 舊版表格末列留有「本機檢查（待填入最終結果）」→ 已填入實際命令、退出碼與版本結果 | 見 7.5 本機檢查紀錄 | 新候選 hosted CI 待 handoff 後由 GitHub bus 收錄 |

### 7.3 獨審退修（候選 `d70b340d5a78b9d22c1e6f537255001313f20b4f`，PR #532）逐項修復對照

> 該輪僅修改三份文件（`docs/verification/phone-acceptance/README.md`、`docs/verification/phone-acceptance/isolated-connection-options.md`、`docs/verification/full-v1-evidence/candidate-refresh/README.md`）。前輪已通過獨審之 `scripts/full_v1_evidence.py`、`scripts/verify_travel_voice.py`、`tests/full_v1/acceptance/*` 與 `rehearsal-a4ef2b2b/` 全數未動。

| 退修項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| **【A】仍有一列多動作（連續第二輪退修）** | `docs/verification/phone-acceptance/README.md`（第一部分與第二部分表格及 3.2）、本文第 4 節 | `d70b340d` 仍合併 A13、A17、A20、A22、A26、A27、B02、B14、B18、B22、B23、B25、B26、B27 → 該輪於兩表前明定「單一動作定義」（「Tab/Shift+Tab 移到某元件後按 Enter/Space」與「移到欄位並輸入文字」各算一個動作），全數拆開並各附預期畫面，同步更新為 **A01–A40**、**B01–B41** 與 3.2 清單（`S01..S13`、`K01..K06`、`V01..V02` 對應編號）（已於 `e5b468ad` 獨審核實消除） | 逐列走查 A01–A40、B01–B41 與 3.2；`python3 scripts/validate_repository.py`、`python3 scripts/check_secret_hygiene.py`、`git diff --check`（詳見 7.5） | 尚未在實體手機與實體鍵盤實走 |
| **【B】鍵盤步驟照字面做不到** | 核對 `clients/full_v1/thread-workbench.mjs`（第 313–353、371–440 行：`release-btn` 328、`return-summary` 331、`return-unresolved` 333、`open-thread-btn` 423、`thread-id-input` 422、`check-transfer-btn` 重繪保留焦點）；修改 `docs/verification/phone-acceptance/README.md` 第二部分 | `d70b340d`：1) B21 未寫 `Shift+Tab` 兩次；2) B18 再按 `Tab` 會移離 `check-transfer-btn`；3) B23 未寫 `Shift+Tab`；4) B28 寫「點或按鍵盤」→ 該輪 B01–B41 全數增列「起點焦點」欄與 `Tab`／`Shift+Tab` 次數及方向：B26 明確連續按兩次 `Shift+Tab`；B23 **不按 `Tab`** 直接按 `Enter`；B30 按一次 `Shift+Tab`；B41 僅寫鍵盤操作（原列四點已於 `e5b468ad` 獨審核實消除；惟 B27 漏蓋單一 session 轉接失敗回到 `ACTIVE` 的情境，已於 7.4 修正） | 對照 `thread-workbench.mjs` DOM 行號逐列走查 B01–B41；`grep -nE '點或按鍵盤' docs/verification/phone-acceptance/`（零命中） | 尚未在實體鍵盤與各平台瀏覽器實走 |
| **【C】蘋果裝置缺前置設定與 iPhone 動態字級差異** | 核對 `docs/verification/workbench-browser/README.md:543`、`clients/full_v1/thread-workbench.html`（`rem` 字級未接系統動態字級）及 Apple 官方說明（`support.apple.com/zh-tw/guide/iphone/ipha4375873f/ios`）；修改 `docs/verification/phone-acceptance/README.md`（前置小節、A33–A35、B04、3.1 回報表） | `d70b340d` 未寫 Mac/iOS Safari 鍵盤設定，A27 寫調系統字體 → 該輪新增「蘋果裝置（macOS／iOS）鍵盤與縮放前置設定」小節（Mac：Safari → 設定 → 進階 →「按下 Tab 鍵來特別標明網頁上的每個項目」＋系統設定 → 鍵盤 →「鍵盤導覽」；iPhone/iPad：設定 → 輔助使用 → 鍵盤與輸入 →「全面鍵盤操控」，已於 7.4 依 Apple 繁中手冊更正並補上空白鍵啟用提醒），並記入 3.1 回報表；A33 分平台（iPhone Safari 用「頁面選單 `aA`」→「頁面縮放」200%，不可只調系統字體；Android Chrome 用「更多」→「縮放…」／無障礙預設縮放） | 文件內容核對與 `python3 scripts/validate_repository.py`（詳見 7.5） | 尚未在實體 Mac Safari 與 iPhone Safari 驗證 |
| **【D】建議方案擋住第二部分** | 修改 `docs/verification/phone-acceptance/isolated-connection-options.md`、`docs/verification/phone-acceptance/README.md`（缺口 2 安全提醒、第二部分導言、3.1、3.4） | `d70b340d` 方案 A ACL 僅准單一手機節點、方案 B 僅提手機裝測試 CA → 該輪寫明方案 A 選項 A1（測試機本機操作，不放寬 ACL）與 A2（ACL 僅多加單一指定第二裝置節點）、方案 B 選項 B1（本機操作）與 B2（第二裝置同熱點並一併暫裝測試 CA），同步更新方案 C/D 說明、暴露範圍、測後逐台移除測試 CA 與雙端關閉驗證（已於 `e5b468ad` 獨審核實消除） | 文件內容核對與 `python3 scripts/validate_repository.py`（詳見 7.5） | 尚未部署或實機連線測試 |
| **順手補：租約 `expires_at` 期限** | 核對 `services/conversations/timeline_projection.py:501-503`、`clients/full_v1/thread-workbench.mjs:129`；修改 `docs/verification/phone-acceptance/README.md`（第 3 點條件、單筆重置備案、第二部分導言、3.1）與 `isolated-connection-options.md`（缺口 1） | 舊版未要求租約 `expires_at` 涵蓋整段實測 → 該輪明確列為第五項初始條件（建議多留 30–60 分鐘餘裕），並說明到期後 `lease_active=false` 不能接手、回覆或交還（已於 `e5b468ad` 獨審核實消除） | 文件內容核對與 `python3 scripts/validate_repository.py`（詳見 7.5） | 尚未在隔離環境實測 |

### 7.4 獨審退修（候選 `e5b468ad5617060daaa67cbd90bed3b1c55916c6`，PR #532）逐項修復對照

> 本輪僅修改兩份文件：`docs/verification/phone-acceptance/README.md` 與 `docs/verification/full-v1-evidence/candidate-refresh/README.md`。`isolated-connection-options.md`、收證工具（`scripts/*`）、測試（`tests/*`）、預演收據（`rehearsal-a4ef2b2b/`）與產品碼全數未動。

| 退修項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| **【1】B27 在轉接失敗時會誤送第二次轉接（連續第二輪同類）＋PBX 輸入值更正** | `tests/full_v1_browser/api.spec.mjs:524-534`（`RETRY-TRANSFER` 斷言失敗後通話回到 `ACTIVE`）、`clients/full_v1/thread-workbench.mjs:328-352`（`#release-btn` 後重新顯示 `#transfer-session` 與 `#transfer-submit`）、`tests/full_v1_browser/api_server.py:246`（`TransferState[state]`）、`connectors/voice_gateway/types.py:102-108`；修改 `docs/verification/phone-acceptance/README.md`（前置第 4 點、A25、B21、B27、3.1）與本文第 4、7 節 | `e5b468ad` B27 寫「單一且已轉接完成 7 次」「仍有多筆 9 次」，未涵蓋單一 session 轉接失敗後通話回到 `ACTIVE`，測試者從「交還」按 7 次 `Tab` 會停在「送出轉接」誤送第二次轉接；PBX 輸入值寫 `FAILED` 非 `TransferState` 列舉 → 本輪改為依畫面判斷：看得到「送出轉接」按 9 次 `Tab`，看不到按 7 次 `Tab`，並註明「確認焦點外框停在『返回』按鈕上才按 `Enter`」；PBX 失敗輸入值全面更正為 `FAILED_NO_AGENT`（說明 `FAILED` 是畫面查核後的狀態） | B21–B28 雙結果走查腳本（`BRIDGED_CONNECTED`：7 次到達 `#back-btn`；`FAILED_NO_AGENT`：第 7 次停在 `#transfer-submit`、第 9 次到達 `#back-btn`；詳見 7.5） | 尚未在實體鍵盤與隔離環境實測 |
| **【2】iPhone 鍵盤設定名稱與啟用鍵不符官方說明（連續第二輪未完全消除）** | Apple 繁中使用手冊 `support.apple.com/zh-tw/guide/iphone/ipha4375873f/ios`；修改 `docs/verification/phone-acceptance/README.md`（前置小節、第二部分表前提醒、3.1）與本文第 4 節、7.3 | `e5b468ad` 寫「鍵盤與鍵入 > 完整鍵盤操作」且 B04、B07–B14、B18–B20、B23、B26、B27、B31、B41 僅寫按 `Enter`（官方手冊未列 `Enter` 可啟用按鈕）→ 本輪前置小節、3.1、本文第 4 節與 7.3 全數改用官方名稱「設定 → 輔助使用 → 鍵盤與輸入 → 全面鍵盤操控」，並在第二部分表前加註：iPhone／iPad 開啟全面鍵盤操控時，凡寫按 `Enter` 啟用按鈕的步驟一律改按**空白鍵（`Space`）** | 字串與交叉核對腳本（確認 `phone-acceptance/README.md` 與本文 7.3 零殘留舊名稱；詳見 7.5） | 尚未在實體 iPhone／iPad 搭配外接鍵盤驗證 |
| **順手補 (a)：A15 清除預填 `inbox`** | `clients/full_v1/thread-workbench.mjs:325`（`<input id="take-over-reason" value="inbox">`）；修改 `docs/verification/phone-acceptance/README.md`（A15） | `e5b468ad` 直接要求輸入中文原因，未提示先清除預填 `inbox` → 本輪明寫先清除預填的 `inbox`，預期畫面註明沒有殘留 `inbox` | 文件內容核對與 `python3 scripts/validate_repository.py`（詳見 7.5） | 尚未在實體手機輸入法實測 |
| **順手補 (b)：新版 iOS Safari 設定路徑** | 修改 `docs/verification/phone-acceptance/README.md`（前置「手機頁面縮放方式」iPhone Safari） | `e5b468ad` 僅寫「設定 → Safari → 頁面縮放」→ 本輪更新為「設定 → App → Safari → 頁面縮放」（並保留舊版 iOS 路徑說明） | 文件內容核對與 `python3 scripts/validate_repository.py`（詳見 7.5） | 尚未在實體 iPhone Safari 實測 |

### 7.5 本機檢查紀錄

**本輪（`e5b468ad` 獨審退修修復，僅改兩份文件）執行結果：**

- `git diff --stat e5b468ad5617060daaa67cbd90bed3b1c55916c6`：僅修改 `docs/verification/phone-acceptance/README.md` 與 `docs/verification/full-v1-evidence/candidate-refresh/README.md` 兩份文件，未動到 `isolated-connection-options.md`、收證工具、測試、預演收據或產品碼。
- 禁用／舊名稱檢查：`docs/verification/phone-acceptance/README.md` 對 `完整鍵盤操作|鍵盤與鍵入|scrollWidth|aria-disabled|#19352f|點或按鍵盤|待填入` 零命中；本文 7.3 對 `完整鍵盤操作|鍵盤與鍵入` 零命中；`phone-acceptance/README.md` PBX 輸入值處皆為 `FAILED_NO_AGENT`。
- B21–B28 雙結果走查與表格完整性腳本（核對 `A01..A40`、`B01..B41` 連號無缺漏、無空欄、3.2 交叉引用一致，並依 `thread-workbench.mjs` `renderThread()` DOM 順序驗證 `BRIDGED_CONNECTED` 7 次 `Tab` 到 `#back-btn`、`FAILED_NO_AGENT` 第 7 次停在 `#transfer-submit`／第 9 次到 `#back-btn`）：退出碼 `0`。
- `python3 scripts/validate_repository.py`（`12` 原始檔、`1511` 本地連結、`5` JS 檔）、`python3 scripts/check_secret_hygiene.py`、`git diff --check`：全數通過，退出碼 `0`（於本節編輯後重新確認）。

**前輪（`d70b340d` 獨審退修修復，僅改三份文件）已核實紀錄：**

- `git diff --stat d70b340d5a78b9d22c1e6f537255001313f20b4f`：僅修改三份文件；`validate_repository.py`（`12` 原始檔、`1511` 本地連結、`5` JS 檔）、`check_secret_hygiene.py`、`git diff --check` 退出碼 `0`（`Claude2` 獨審 `e5b468ad` 亦複驗通過）。

**前輪已核實並保留（本輪未動相關檔案，不重跑無關程式碼測試）：**

- `python3 -m pytest tests/full_v1/acceptance/test_candidate_refresh_collect.py -v`：**10 passed**，退出碼 `0`（4.72s，Python 3.12.3／pytest 8.3.4，含暫存 Git repo 實跑 `git show`＋AST 比對與 `rehearsal-a4ef2b2b` 嚴格驗證；`Claude2` 獨審 `d70b340d` 亦重跑 10/10 通過）。
- `python3 -m pytest tests/full_v1/acceptance --ignore=tests/full_v1/acceptance/test_cross_channel_knowledge.py -q`：**369 passed**，退出碼 `0`（43.30s，含雙版 `867d35bb` vs 當前分支工作台反例對照）。`test_cross_channel_knowledge.py` 因本機系統 Python 未安裝 `psycopg`（`ModuleNotFoundError: No module named 'psycopg'`）略過收集，留待 hosted CI 安裝 `db/requirements.txt` 後完整執行。
- `python3 scripts/full_v1_evidence.py collect --sha a4ef2b2bacd9196437f546ce1ab361eee94d44e3 --from-github --run-id 51956741896 --run-attempt 1 --rehearsal --output-dir docs/verification/full-v1-evidence/candidate-refresh/rehearsal-a4ef2b2b`：退出碼 `1`（預期，`69 passed`、`3 external_pending`、`0 failed/skipped/not_run/errors`、`template_source_sha: 541bb21d...`、`case_ast_comparison: unchanged_count=72 / changed=[] / uncomparable=[]`、`observed_not_reused: [V1-AT-047, V1-AT-059, V1-AT-060]`、`31/31 scenarios`；`Claude2` 獨審 `d70b340d` 亦重抓 run `51956741896` 驗證產出完全相同）。
- `python3 scripts/full_v1_evidence.py a4ef2b2bacd9196437f546ce1ab361eee94d44e3 docs/verification/full-v1-evidence/candidate-refresh/rehearsal-a4ef2b2b/rows.json`：退出碼 `1`（預期，`complete: false`，`counts: {passed: 69, failed: 0, skipped: 0, not_run: 0, external_pending: 3}`，`errors: []`，缺口僅 `V1-AT-047`、`V1-AT-059`、`V1-AT-060`）。
- `git diff origin/dev -- scripts/full_v1_evidence.py | grep '^-' | grep -v '^---'`：無輸出（確認原有 `audit()`、`check_row()`、`prepare_receipt()`、`read_receipt()`、`read_raw_receipt()`、`read_matrix()` 等函式零刪改）。
- **未於本機執行**：`tests/db`（本 VM 無 PostgreSQL 16，交 hosted CI `db-repository-tests`）、`test_cross_channel_knowledge.py`（本機缺 `psycopg`，交 hosted CI `validate`）、`workbench-browser.yml`（本 VM 禁跑 Playwright／server）、實體手機與鍵盤操作、真實渠道與供應商、部署／隧道／付費。

---

## 8. DEV-72 交付品質與驗收對照（`AI_COLLABORATION_GUIDE.md` §0.7）

> 範圍聲明：本卡 `VOICE-E2E-TRAVEL-01-DEV-72` 僅修改 `docs/verification/full-v1-evidence/candidate-refresh/README.md`；未改動 `rehearsal-a4ef2b2b/`、未新增腳本／第二份流程／替代驗收器、未修改產品碼或母卡 `VOICE-E2E-TRAVEL-01` 狀態。

### 8.1 DEV-72 九項驗收逐項核對表

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| 1. 保留原 DEV-70、DEV-71、動態業態與題庫依賴，另確認 `FV1-RAG-ANSWER-QUALITY` 與 `FV1-RETIRE-DUPLICATES` 含所有上游均合併；新基準完整 CI 通過 | 本文第 1.1、1.2 節；`ai-status.sh show` 遞迴展開 14 項依賴與 `git merge-base --is-ancestor` | DEV-69 停在 `a4ef2b2b`（run `51956741896`，缺 6 項前置及 8 項上游） → DEV-72 更新至 `origin/dev@7cbc4c32ba2b6246d8d5ae71306a0d915e2ca673`，14/14 合併祖先確認通過 | `git merge-base --is-ancestor <merge_sha> 7cbc4c32` 全 14 項 exit 0；`push/dev` run `53183567874`（`validate` `10728 passed`、`db-repository-tests` `1881 passed`、`db-migration-lifecycle` `success`）與 `53183567899`（`workbench-browser` `63/63`、`workbench-api-browser` `102/102`）全數 `success`（未使用 PR 分支 CI） | 所有 CI 皆為合成資料／拋棄式 PG16／瀏覽器模擬；母卡新候選 PR 合併後須對 `NEW_MERGE_SHA` 重跑完整 CI |
| 2. DEV-69 的缺陷複驗在新基準仍通過 | 本文第 2.1 節；`tests/full_v1/acceptance/test_travel_voice_candidate_regressions.py`、`tests/db/full_v1_*` | `867d35bb` 失敗重現（本機 Node DOM `65/89` 失敗 24 項、timeline `20/31` 失敗 11 項；hosted `53183567874` 亦重現雙版對照失敗） → `7cbc4c32` 全數通過 | 本機 `python3 -m pytest tests/full_v1/acceptance/test_travel_voice_candidate_regressions.py -q --tb=short`（`4 passed`，exit 0，`7cbc4c32` DOM `89/89`、timeline `31/31`）；hosted `53183567874` 驗證 `test_travel_gateway_pg` 22/22、`test_transfer_after_close` 16/16、`test_canary_thread_gate` 9/9、`test_demand_revision` 27/27、`test_package_demand_revision` 30/30、`test_booking_confirmation` 16/16、`test_transfer_attempt_http` 21/21 | 非真實電話／渠道／供應商證據 |
| 3. 母卡由當時指派的審查者本人（目前 `Claude2`）依 DEV-69 §5 退回並有原生紀錄，或已記明未執行的原因與條件 | 本文第 5.2、5.3 節；`ai-status.sh show VOICE-E2E-TRAVEL-01` | DEV-69 §5.2 含過時 CLI 路徑 `orchestrator-a4ef2b2b...` → 已改為 `.artifacts/releases/active/...`（指向 `orchestrator-db73f599...`），保留 `REVIEWED_SHA="8bef10d9..."` 提醒並記錄未執行原因 | 母卡現為 `status: acceptance`、`candidate_sha: 8bef10d9...`、`merge_sha: 867d35bb...`、`acceptance_evidence: null`；`Antigravity` 未執行 `reopen`、未切換身分 | 待 `Claude2` 獨審 DEV-72 後由本人決定並執行原生 `reopen`（或於原生紀錄明記拒絕原因） |
| 4. 沒有登錄任何正式驗收 | 本文頂部警告、第 5.3 節、第 6.2 節 | 核對 `VOICE-E2E-TRAVEL-01` `acceptance_evidence` 為 `null`；DEV-72 全程未呼叫 `record-acceptance` 或 `done` | `ai-status.sh show VOICE-E2E-TRAVEL-01` 確認 `required_acceptance` 七項保留且 `acceptance_evidence: null` | 七項正式驗收均待母卡重開與新 PR 合併後重新收齊 |
| 5. 同候選完成 CI 及獨立審查 | 本 PR 與 `ai-status.sh handoff` | 僅改 `docs/verification/full-v1-evidence/candidate-refresh/README.md` | 驗證命令與 PR `validate-fast` 結果見本次 handoff（`HEAD == origin branch == PR head`） | `Claude2` 獨立審查 pending、核准後 `ci-full` 與合併 pending |
| 6. 更新原 `candidate-refresh/README.md`，修正錯誤命令及過時引用，不加腳本、第二份流程或替代驗收器 | 本文第 1–6 節；對照 `scripts/full_v1_evidence.py`、`scripts/verify_travel_voice.py`、`tests/voice_evidence_test.py`、`tests/test_travel_voice_release_matrix_evidence.py` | DEV-69 §6.2 誤把 72 列 `full-v1/rows.json` 傳給 `verify_travel_voice.py`；§4 誤稱缺口 1、2 未補；§5 含過時 `STATUS_CLI`；§6.2 migration 停在 `0017` → 已逐一直接修正並明確列出 `full_v1_evidence.py`（72 列）與 `verify_travel_voice.py`（19 列主清單＋同目錄 `v1.json` 60 列／`ucv.json` 12 列及原收據、同合併 SHA） | `git status --short` 僅見本檔異動；無新腳本／預演目錄／替代流程 | — |
| 7. 實跑舊指令重現 `invalid_rows` 60 及缺七鍵，依 `tests/voice_evidence_test.py` 既有正反例驗新說明；缺外證維持 `external_pending`、合成預演不可列正式通過 | 本文第 3 節、第 6.2 節與下表 8.2 實測紀錄 | 實跑舊指令：`EXIT_CODE=1`、`invalid_rows` 60（`1..60`）、七鍵全 `["missing_id"]`、12 `UCV-AT` 全敗 → 新契約由既有正反例測試驗證通過（且 `external_acceptance` 恆為 `external_pending`） | 見下方 8.2 完整命令、數量與退出碼 | `voice_evidence_test.py` 含 1 項 `skip`（缺 `psycopg`），如實分列；hosted `validate` 已跑 290/290 全過 |
| 8. 核對同一受管入口雙角色流程、舊路徑刪改證據及 `UI-01～23`／`J-01～16`；由原母卡新 PR merge SHA 重新收證 | 本文第 2.2 節、第 6.1–6.2 節；引用 `docs/ux/unified-conversation/interaction-evidence.md` | 已核對 `FV1-UI-TRAVELER`／`WORKSPACE`／`THREAD-CONTENT`／`MERCHANT`／`OPERATIONS`／`DEV-71` 與 `FV1-RETIRE-DUPLICATES` 刪改證據，並記明 `scenarios.json` 未參數化項目與 `docs/sd/full-v1-interaction-contract.md` 須回各自原卡 | `interaction-evidence.md` 追蹤表與 `7cbc4c32` 同版 `53183567899`（`63/63`、`102/102`） | 缺真實外部來源與未涵蓋變體仍待對應原卡與母卡新候選收證 |
| 9. 原卡處理渠道與金流授權、DRTS／SIP／WebRTC、正式 RAGFlow、Google 設計成果與實機 047／059／060、矩陣及復原；前六項完成及另獲授權才驗 `canary_recovery` | 本文第 4 節、第 6.2 節七項核對清單 | 明確列出各項外部條件與先後順序，不擅自對外傳資料、部署或執行交易 | 靜態文件與界線核對 | 全部外部環境、帳號授權、實機操作、正式 RAGFlow、Google 設計審查與 `canary_recovery` 均未執行（維持待驗） |

### 8.2 DEV-72 本機驗證與舊指令重現紀錄（於 `7cbc4c32ba2b6246d8d5ae71306a0d915e2ca673` 執行）

| 檢查項目 | 實際命令 | 退出碼 | 結果摘要（pass／fail／skip 分列） |
| --- | --- | --- | --- |
| 舊指令錯誤重現 | `python3 scripts/verify_travel_voice.py a4ef2b2bacd9196437f546ce1ab361eee94d44e3 docs/verification/full-v1-evidence/candidate-refresh/rehearsal-a4ef2b2b/rows.json` | `1` | `mode: "unknown"`、`structure_complete: false`、`external_acceptance: "external_pending"`、`structurally_valid: []`、`len(invalid_rows) == 60`（`[1..60]`）、七項正式驗收鍵全為 `["missing_id"]`、12 項 `UCV-AT-001..012` 全敗 |
| `voice_evidence_test.py` 完整套件 | `python3 -m pytest tests/voice_evidence_test.py -q --tb=short` | `0` | `282 passed, 0 failed, 1 skipped`（93.18s；skip 為本機缺 `psycopg` 之 `test_section_rules_follow_product_contracts`；hosted `53183567874` `validate` 為 `283/283 passed`） |
| `voice_evidence_test.py` 聚焦正反例 | `python3 -m pytest tests/voice_evidence_test.py -k "test_structure_never_grants_acceptance or test_each_required_row or test_duplicate_and_invalid_input or test_missing_files_and_version" -v --tb=short` | `0` | `23 passed, 260 deselected`（9.32s） |
| `test_travel_voice_release_matrix_evidence.py` 完整套件 | `python3 -m pytest tests/test_travel_voice_release_matrix_evidence.py -q --tb=short` | `0` | `55 passed, 0 failed, 0 skipped`（20.56s） |
| `test_travel_voice_release_matrix_evidence.py` 聚焦正反例 | `python3 -m pytest tests/test_travel_voice_release_matrix_evidence.py -k "test_full_release_stays_pending or test_unresolved_matrix_reference or test_external_requirements or test_independently_passing_ucv_must_match_journey or test_unknown_id_does_not_count_as_complete" -v --tb=short` | `0` | `11 passed, 44 deselected`（4.09s） |
| `test_candidate_refresh_collect.py` | `python3 -m pytest tests/full_v1/acceptance/test_candidate_refresh_collect.py -q --tb=short` | `0` | `16 passed, 0 failed, 0 skipped`（3.45s；確認 `rehearsal-a4ef2b2b/` 完整保留未改） |
| `test_travel_voice_candidate_regressions.py` | `python3 -m pytest tests/full_v1/acceptance/test_travel_voice_candidate_regressions.py -q --tb=short` | `0` | `4 passed, 0 failed, 0 skipped`（3.70s；`867d35bb` 失敗重現，`7cbc4c32` DOM `89/89`、timeline `31/31` 全過） |
| 新基準 `collect --rehearsal` 預演（暫存目錄） | `python3 scripts/full_v1_evidence.py collect --sha 7cbc4c32ba2b6246d8d5ae71306a0d915e2ca673 --from-github --run-id 53183567874 --run-attempt 1 --rehearsal --output-dir /tmp/dev72-rehearsal-7cbc4c32` | `1`（預期） | `passed: 62, failed: 0, skipped: 0, not_run: 7, external_pending: 3, errors: []`（7 列 AST 變更清空 `observed`；`scenarios.json` 1 項未參數化 nodeid 記 `outcomes: []` 但 CI 兩參數案例皆 `PASSED`；驗證後已刪除暫存目錄） |
| 新基準未修改稽核 CLI | `python3 scripts/full_v1_evidence.py 7cbc4c32ba2b6246d8d5ae71306a0d915e2ca673 /tmp/dev72-rehearsal-7cbc4c32/rows.json` | `1`（預期） | 與 `collect` 完全一致（`complete: false`、`errors: []`，缺口為 7 列 `missing_observed`＋3 列 `external_pending`） |
