# FV1-EXECUTION-TOOLS-DEV-3 的 CI 阻塞決策（已解除，父卡維持 done）

2026-12-21，`FV1-EXECUTION-TOOLS-DEV-3-UNBLOCK-PLANNING-DECISION`，`Antigravity` 修訂，`Codex` 審查。

> **現行狀態（合併 `origin/dev` `ddda20e2b1db0f6289d568dae004f8f48100ed64` 後）**：原阻塞源自 `#293` 的共用語音冪等回歸，已由 PR [#346](https://github.com/ajoe734/travel-ai-platform/pull/346)（`e6bb498621d2ebe87a4a95e8faa2c897306bafa0`）修復並合入 `dev`。父卡 `FV1-EXECUTION-TOOLS-DEV-3`（PR [#316](https://github.com/ajoe734/travel-ai-platform/pull/316)）最終候選 `c77771ac85db2b5f58d4289a39ecc5eda5d4ed8e` 已通過同版獨審與兩組 hosted 必要 CI，並合入 `dev`（`f7d4c1b89982dfb380e22bf1c4ec6ca6557453f2`）；經 `ai-status.sh show FV1-EXECUTION-TOOLS-DEV-3` 核實仍為 `done`。**不重開、不覆寫父卡，亦不再執行任何舊版「另派共用修復／維持父卡 blocked／重跑舊候選」指示。** 本檔保留舊失敗與根因判斷歷史以利稽核。

## 現行決策與父任務處置

1. **無產品或契約決策缺口，維持 UCV-05 / ADR 0007–0009 設計**：文字與語音共用唯一 Travel Agent 編排入口 `services/conversations/agent.py:run_turn`，模型回傳後全路徑重讀可信快照、TX1 鎖內以 `database_now` 重驗原批准／報價／商家授權、撤權或租期耗盡零外送、`PENDING` 保持等待、`UNKNOWN` 僅查原 `business_operation_key`、TX2 原子回寫 `TOOL_RECEIPT` 與 `Thread.ToolResult`。
2. **父卡 `#316` 已完成並合入 `dev`**：
   - 最終候選：`c77771ac85db2b5f58d4289a39ecc5eda5d4ed8e`（分支 `codex/fv1-execution-tools-dev-3`，正常合併含 `#346` 的 `origin/dev` `aae05d4` 與原候選 `8a920bfe2a3c1fe66858f276f51e412686834bfb`）。
   - 同版獨審：`Antigravity` 核准（`reviewed_sha=c77771ac85db2b5f58d4289a39ecc5eda5d4ed8e`）。
   - 同版 hosted 必要 CI 全通過（`ci_status=success`，`ci_sha=c77771ac85db2b5f58d4289a39ecc5eda5d4ed8e`）：
     - PR run `50749814727`：`validate` [156603920755](https://github.com/ajoe734/travel-ai-platform/actions/runs/50749814727/job/156603920755) SUCCESS、`db-repository-tests` [156603921096](https://github.com/ajoe734/travel-ai-platform/actions/runs/50749814727/job/156603921096) SUCCESS、`db-migration-lifecycle` [156603921267](https://github.com/ajoe734/travel-ai-platform/actions/runs/50749814727/job/156603921267) SUCCESS。
     - Push run `50749809557`：`validate` [156603904513](https://github.com/ajoe734/travel-ai-platform/actions/runs/50749809557/job/156603904513) SUCCESS、`db-repository-tests` [156603904163](https://github.com/ajoe734/travel-ai-platform/actions/runs/50749809557/job/156603904163) SUCCESS、`db-migration-lifecycle` [156603904567](https://github.com/ajoe734/travel-ai-platform/actions/runs/50749809557/job/156603904567) SUCCESS。
   - 合併結果：2026-12-21T07:42:52Z 合入 `dev`，`merge_sha=f7d4c1b89982dfb380e22bf1c4ec6ca6557453f2`，`merge_reachability=verified`。
   - 機器狀態核實：`status=done`、`next="GitHub reconciled candidate c77771ac85db from PR #316."`；本卡**不重開、不覆寫**父卡任何欄位。
3. **本 helper 任務已移除的過時現行指示**：
   - **不再要求** Supervisor 另派共用修復任務或指派 `Codex2` 修復 `#293`／`connectors/voice_gateway/boundary.py`。
   - **不再要求**維持父卡 `blocked`／`waiting_for=Codex2`，亦**不得**在結案本 helper 時透過 `PARENT_STATUS=blocked`／`PARENT_WAITING_FOR=Codex2` 覆寫已 `done` 的父卡（控制面歷史欄位仍殘留舊值時，須以父卡現行 `done` 與本修訂為準，禁止將父卡退回 `blocked`）。
   - **不再要求**重跑或恢復舊候選 `8a920bfe2a3c1fe66858f276f51e412686834bfb`（原路徑 A／B）或重開 PR #316。
4. **範圍邊界維持不變**：本解阻分支保留已發布 commit `b712d4a5dc0cb84c3ea99f352d402de7f920202d`，正常 `git merge origin/dev`（`ddda20e2b1db0f6289d568dae004f8f48100ed64`，合併提交 `4e27fe22912dfe1857dd0a9b5970ad40f1a1db4b`），相對於 `origin/dev` 僅修訂本規劃文件，不更動產品程式碼、測試或父卡狀態。

## `#346` 實際修正摘要

PR [#346](https://github.com/ajoe734/travel-ai-platform/pull/346)（任務 `FV1-INTERACTION-DESIGN-DEV-2-UNBLOCK-MANUAL-UNBLOCK`，候選 `8ec4b9b241356e283968a407439189cfbf80faff`，`Antigravity` 實作、`Codex` 審查，2026-12-21T06:50:42Z 合入 `dev` 為 `e6bb498621d2ebe87a4a95e8faa2c897306bafa0`）以最小契約修復解決 `#293` 回歸，無須改寫 `connectors/voice_gateway/boundary.py`：

- [connectors/idempotency.py](../../../connectors/idempotency.py)（`IdempotencyStore.update_result`，第 208–236 行）：新增 keyword-only 參數 `update_external_reference: bool = False`，預設不覆寫 `record.external_reference` 與 `created_count`，恢復 `#293` 前契約，使語音 Gateway 保留內部 `execution_ref` 收據綁定。
- [connectors/providers/controlled.py](../../../connectors/providers/controlled.py)：於 `dispatch`（第 182 行）與 `reconcile`（第 219 行）兩處 `self._ledger.update_result(...)` 呼叫顯式傳入 `update_external_reference=True`，保留供應商權威 `external_reference` 供 `lookup` 查核。
- [tests/full_v1/connectors/test_controlled_provider_adapter.py](../../../tests/full_v1/connectors/test_controlled_provider_adapter.py)：補齊預設保留 `external_reference` 與顯式 `update_external_reference=True` 的回歸測試。

## `#334` 的後續分工（母卡 `FV1-EXECUTION-TOOLS`）

依已合入 `dev` 的 PR [#334](https://github.com/ajoe734/travel-ai-platform/pull/334)（[FV1-EXECUTION-TOOLS-UNBLOCK-PLANNING-DECISION.md](../FV1-EXECUTION-TOOLS/FV1-EXECUTION-TOOLS-UNBLOCK-PLANNING-DECISION.md)，候選 `a2b63103389ad2debe1ed762e7e9c3c429d7eb62`，合併提交 `a41008ce721ec2b5d3ad63b279ed79969248a02b`，2026-12-21T07:56:43Z）：

- **前置共用件皆已合入 `dev`**：
  - `#316`（`f7d4c1b89982dfb380e22bf1c4ec6ca6557453f2`）：`services/conversations/agent.py:run_turn` 唯一 Agent 編排入口與訂位路徑。
  - `#321`（`6d533f1f4a1cf3bcbf5acf34d5ad8e37f955a6a3`，候選 `96cd1cd6096bc2b5d08174f9ca3bdd2a1da1b53b`，2026-12-21T07:50:06Z）：shared schema 與 `specs/full_v1/shared/thread_scope.py` 的 `PROPOSAL_TOOL_BY_OPERATION`、`check_tool_result`。
  - `#346`（`e6bb498621d2ebe87a4a95e8faa2c897306bafa0`）：`IdempotencyStore.update_result` 預設保留收據鍵與受控供應商顯式覆寫。
- **後續責任歸屬母卡 `FV1-EXECUTION-TOOLS`**（現行 `status=in_progress`，owner `Codex`、reviewer `Antigravity`）：
  1. 沿用 `services/aftercare/thread_tools.py` 的 `check_selection` 與 `submit_remedy`，在 `tests/full_v1/aftercare/test_thread_tools.py` 補齊改期、取消、退款正反例；維持 `services/execution/travel_tools.py` 的 `TOOLS` 白名單，未接通工具不得曝光。
  2. 在唯一入口 `services/conversations/agent.py:run_turn` 依正式 operation 分派新提案與舊收據查核並保留訂位路徑，不得把售後交給訂位 fallback、唯讀工具或另一個語音執行器。
  3. 逐項開放 `aftercare.reschedule`、`aftercare.cancel`、`aftercare.refund`（各自僅配對同名加 `.propose` 工具）；重載 tenant、身分與 grant、渠道能力、Case／Work、資源、政策、同意與批准內容、兩種 owner 及期限，退款限原訂單原付款途徑；完成回寫 Thread 與投影原案後，才同步更新模型 catalog 與 `gateway_tools` 的 `MUTATE` 分類。
  4. 保留四項母卡驗收（`context_policy`、`trusted_execution`、`operation_once`、`durable_gap`）、真實渠道接線與外部驗收責任。

## 舊失敗與判斷歷史（僅作稽核保留，不再作為現行指示）

### 舊版 PR #337 候選 `b712d4a5dc0cb84c3ea99f352d402de7f920202d` 紀錄

- `b712d4a5dc0cb84c3ea99f352d402de7f920202d`（僅新增本規劃文件 80 行）曾於 2026-12-21T05:36:47Z 獲 `Codex` 獨審核准；但因建於 `#346` 前的 `dev` 基線（`13ddc093a2ac2abb2fcf60b935d97b6ca831f53b`），同 SHA 兩組 `validate` 皆失敗：
  - PR run `50736431887`：`validate` [156561619075](https://github.com/ajoe734/travel-ai-platform/actions/runs/50736431887/job/156561619075) **FAILURE**；`db-repository-tests` [156561619249](https://github.com/ajoe734/travel-ai-platform/actions/runs/50736431887/job/156561619249) SUCCESS；`db-migration-lifecycle` [156561619568](https://github.com/ajoe734/travel-ai-platform/actions/runs/50736431887/job/156561619568) SUCCESS。
  - Push run `50736410024`：`validate` [156561550792](https://github.com/ajoe734/travel-ai-platform/actions/runs/50736410024/job/156561550792) **FAILURE**；`db-repository-tests` [156561550260](https://github.com/ajoe734/travel-ai-platform/actions/runs/50736410024/job/156561550260) SUCCESS；`db-migration-lifecycle` [156561550579](https://github.com/ajoe734/travel-ai-platform/actions/runs/50736410024/job/156561550579) SUCCESS。
- 舊版 commit `b712d4a5dc0cb84c3ea99f352d402de7f920202d` 保留於分支歷史中（未 rebase／amend／force push），上述失敗紀錄持續留存。

### 舊版父卡 PR #316 候選 `8a920bfe2a3c1fe66858f276f51e412686834bfb` 紀錄

- 舊候選 `8a920bfe2a3c1fe66858f276f51e412686834bfb`（基線 `f8e4962b6d3b697ebe5066bcfba9282c88c42a6c`，僅異動 `services/conversations/agent.py` +252 行與 `tests/full_v1/booking/test_agent_orchestration.py` +310 行）曾獲 `Antigravity` 同版獨審核准，且兩組 hosted DB／migration 通過，但 `validate` 因 `#293` 回歸失敗：
  - PR `db-repository-tests` [156524411043](https://github.com/ajoe734/travel-ai-platform/actions/runs/50724602592/job/156524411043) SUCCESS；Push `db-repository-tests` [156524395485](https://github.com/ajoe734/travel-ai-platform/actions/runs/50724597503/job/156524395485) SUCCESS。
  - PR `db-migration-lifecycle` [156524411337](https://github.com/ajoe734/travel-ai-platform/actions/runs/50724602592/job/156524411337) SUCCESS；Push `db-migration-lifecycle` [156524394899](https://github.com/ajoe734/travel-ai-platform/actions/runs/50724597503/job/156524394899) SUCCESS。
  - PR `validate` [156524411214](https://github.com/ajoe734/travel-ai-platform/actions/runs/50724602592/job/156524411214) **FAILURE**；Push `validate` [156524395303](https://github.com/ajoe734/travel-ai-platform/actions/runs/50724597503/job/156524395303) **FAILURE**。
- 當時另核實 `FV1-VOICE-GATEWAY-DEV-2`（PR [#327](https://github.com/ajoe734/travel-ai-platform/pull/327)，`7d01ca73567c37ca6b522def833a0708b1cf8001`）與 `origin/dev`（`13ddc093a2ac2abb2fcf60b935d97b6ca831f53b`）在 `connectors/` 與 `tests/full_v1/voice/gateway_contract/` 零差異，故未併入該卡；另亦與姊妹解阻單 PR [#325](https://github.com/ajoe734/travel-ai-platform/pull/325)、[#328](https://github.com/ajoe734/travel-ai-platform/pull/328)、[#329](https://github.com/ajoe734/travel-ai-platform/pull/329) 及母卡 [#334](https://github.com/ajoe734/travel-ai-platform/pull/334) 識別同源阻塞。

### 原先 `#293` 根因定位與跨卡 fence 紀錄

- 依 [語音契約](../../../docs/sd/voice-gateway-boundary.md)，重播操作須先核對收據與授權，再比較 payload hash。[#293](https://github.com/ajoe734/travel-ai-platform/pull/293)（`1dbf643a28e55589a0f5045e8d89895780e98595`，父提交 `427bb8da38efb9d190d3ba1c6d9bd6667fc0f046`）讓 `IdempotencyStore.update_result` 無條件覆寫非空 `record.external_reference`，導致 [connectors/voice_gateway/boundary.py](../../../connectors/voice_gateway/boundary.py)（派送前以 `exec_*` 登記、4 處 `update_result` 傳入 `result.operation_ref`）在重播 `_handle_tool_proposal` 時直接以 `operation_ref` 查詢 `_dispatch_receipts` 而提早拋出 `RECEIPT_MISSING`，遮蔽 `BUSINESS_KEY_CONFLICT`。
- 初版提案曾建議由 `Codex2` 另修 `boundary.py` 並保留 `controlled.py` lookup 語意；最終由 `#346` 採最小契約修復（預設不覆寫 `external_reference`，由 `controlled.py` 顯式 opt-in）完成，不再需要修改 `boundary.py`。
- 初版 worker 嘗試對父卡執行 `ai-status.sh note FV1-EXECUTION-TOOLS-DEV-3 ...` 遭跨卡 fence 拒絕（exit 1：`Dispatched worker cannot mutate a different task`）；本次修訂同樣嚴守跨卡 fence，未修改父卡。
- 歷史隔離重現結果（Python 3.12.3）：`427bb8da` 56 過（exit 0）；`1dbf643a`、`13ddc093`、`8a920bfe` 皆 1 failure + 23 errors（exit 1）；單例 `test_operation_isolation_and_payload_conflict` 實得 `RECEIPT_MISSING` 而非 `BUSINESS_KEY_CONFLICT`（exit 1）；將 `427bb8da:connectors/idempotency.py` 置換至匯出副本 `8a920bfe` 恢復 56 過（exit 0）。原可重跑歷史隔離重現指令保留如下：

```bash
python3 --version
d=$(mktemp -d)
trap 'rm -rf "$d"' EXIT
for rev in 427bb8da38efb9d190d3ba1c6d9bd6667fc0f046 1dbf643a28e55589a0f5045e8d89895780e98595 13ddc093a2ac2abb2fcf60b935d97b6ca831f53b 8a920bfe2a3c1fe66858f276f51e412686834bfb; do
  mkdir "$d/$rev"
  git archive "$rev" connectors tests/full_v1/voice/gateway_contract specs docs/sd | tar -xf - -C "$d/$rev"
  echo "=== REV $rev ==="
  (cd "$d/$rev" && python3 -B -m unittest discover -s tests/full_v1/voice/gateway_contract) 2>&1 | tail -n 10
  echo "REV $rev exit=${PIPESTATUS[0]}"
done
(cd "$d/8a920bfe2a3c1fe66858f276f51e412686834bfb" && python3 -B -m unittest tests.full_v1.voice.gateway_contract.test_dual_catalog_isolation.DualCatalogIsolationTest.test_operation_isolation_and_payload_conflict) 2>&1 | tail -n 12
echo "SINGLE exit=${PIPESTATUS[0]}"
git show 427bb8da38efb9d190d3ba1c6d9bd6667fc0f046:connectors/idempotency.py > "$d/8a920bfe2a3c1fe66858f276f51e412686834bfb/connectors/idempotency.py"
echo "=== REV 8a920bfe WITH 427bb8d idempotency.py ==="
(cd "$d/8a920bfe2a3c1fe66858f276f51e412686834bfb" && python3 -B -m unittest discover -s tests/full_v1/voice/gateway_contract) 2>&1 | tail -n 10
echo "SWAP exit=${PIPESTATUS[0]}"
```

## 新版驗收與重現證據表（`AI_COLLABORATION_GUIDE.md` §0.7）

本次合併基底：保留 `b712d4a5dc0cb84c3ea99f352d402de7f920202d`，正常合併 `origin/dev` `ddda20e2b1db0f6289d568dae004f8f48100ed64` 得 `4e27fe22912dfe1857dd0a9b5970ad40f1a1db4b`（已核實包含 `b712d4a5`、`e6bb4986`、`f7d4c1b8`、`a41008ce` 四項祖先）。後續僅提交本文件修訂；最終 `CANDIDATE_SHA`、`CANDIDATE_BRANCH` 與 PR #337 同 SHA hosted CI 由 handoff 與 GitHub bus 核對。

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| 透過正式規劃文件收斂決策與處置（Acceptance 1–2） | 本文件；`connectors/idempotency.py:208-236`；`connectors/providers/controlled.py:182,219`；PR #346（`e6bb4986`）、PR #316（`c77771ac` → `f7d4c1b8`）、PR #321（`6d533f1f`）、PR #334（`a41008ce`） | 舊版要求另派共用修復、維持父卡 `blocked` 與重跑 `8a920bfe`；新版保留歷史並更新為 `#346` 已修正、`#316` 已合入 `dev` 且維持 `done`、`#334` 明確後續分工 | `git merge-base --is-ancestor` 四項皆 exit 0；`ai-status.sh show FV1-EXECUTION-TOOLS-DEV-3` 確認 `status="done"`、`candidate_sha="c77771ac85db2b5f58d4289a39ecc5eda5d4ed8e"`、`merge_sha="f7d4c1b89982dfb380e22bf1c4ec6ca6557453f2"`、`merge_reachability="verified"` | 本文件修訂不修改任何產品碼或父卡狀態；控制面既有 `resolved_parent_status` 舊值不得覆寫已 `done` 的父卡 |
| `gateway_contract` 原失敗單例與全套回歸 | `connectors/idempotency.py:208-236`、`connectors/voice_gateway/boundary.py`、`tests/full_v1/voice/gateway_contract/test_dual_catalog_isolation.py` | 舊基線 `13ddc093`／`8a920bfe`：單例 `RECEIPT_MISSING` 遮蔽 `BUSINESS_KEY_CONFLICT`（exit 1）、全套 1 failure + 23 errors（exit 1）→ 合併 `origin/dev`（含 `#346`）後：單例 1/1 OK（exit 0）、全套 56/56 OK（exit 0） | Python 3.12.3：`python3 -B -m unittest tests.full_v1.voice.gateway_contract.test_dual_catalog_isolation.DualCatalogIsolationTest.test_operation_isolation_and_payload_conflict -v`（0.006s，exit 0）；`python3 -B -m unittest discover -s tests/full_v1/voice/gateway_contract -v`（Ran 56 tests in 0.343s，OK，exit 0） | 正式 Gateway 邊界邏輯，外部執行仍為模擬；未接真實語音供應商或渠道 |
| `controlled provider adapter` 回歸 | `connectors/providers/controlled.py:182,219`、`tests/full_v1/connectors/test_controlled_provider_adapter.py` | 本次合併樹驗證 `#346` 保留 `update_external_reference=True` 查核語意與預設保留契約：27 passed（exit 0） | `/tmp/fvenv/bin/python`（Python 3.12.3、pytest 9.2.0）：`/tmp/fvenv/bin/python -B -m pytest -q tests/full_v1/connectors/test_controlled_provider_adapter.py`（27 passed in 1.00s，exit 0） | 系統預設 `/usr/bin/python3` 無 `pytest`，改用 `/tmp/fvenv/bin/python`；未接真實供應商 |
| `ENG-09` 相關驗證 | `.github/workflows/repository-validation.yml`、`scripts/eng09_preflight.py`、`scripts/check_secret_hygiene.py`、`tests/eng09_scripts_test.py`、`tests/eng09_fault_drill_test.py`、`tests/workbench_frontend_test.cjs` | 合併樹全數通過（exit 0） | `python3 -B scripts/eng09_preflight.py --env-file .env.example --example`（exit 0）；`python3 -B scripts/check_secret_hygiene.py`（exit 0）；`/tmp/fvenv/bin/python -B -m pytest -q tests/eng09_scripts_test.py tests/eng09_fault_drill_test.py`（9 passed, 7 warnings in 0.28s，exit 0，7 warnings 為既有的 `jsonschema.RefResolver` DeprecationWarning）；`node tests/workbench_frontend_test.cjs`（11/11 passed，exit 0） | 本機未執行 `tests/db`／hosted PostgreSQL、瀏覽器／Playwright 或部署；完整 `pytest tests --ignore=tests/db` 由新版 push 與 PR hosted `validate` CI 驗證 |
| 文件連結、`repository validation` 與交付證據（Acceptance 3–4） | 僅異動 `support/unblock/FV1-EXECUTION-TOOLS-DEV-3/FV1-EXECUTION-TOOLS-DEV-3-UNBLOCK-PLANNING-DECISION.md` | 純文件修訂，無產品新舊版差異；不重開或覆寫父卡 `FV1-EXECUTION-TOOLS-DEV-3`（維持 `done`） | 定稿後重跑 `python3 -B scripts/validate_repository.py`、`git diff --check origin/dev...HEAD`、`git diff --name-only origin/dev...HEAD` 與相對連結存在性核對（皆於 handoff 前實跑確認 exit 0） | 新版 `CANDIDATE_SHA` 的 push 與 PR #337 必要 hosted CI（`validate`、`db-repository-tests`、`db-migration-lifecycle`）待推送後由 GitHub bus 收錄，舊版 `b712d4a5` 失敗紀錄保留不抹除 |
