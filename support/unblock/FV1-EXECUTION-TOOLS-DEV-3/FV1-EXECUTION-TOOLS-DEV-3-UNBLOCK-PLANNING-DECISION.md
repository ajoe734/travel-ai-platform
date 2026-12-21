# FV1-EXECUTION-TOOLS-DEV-3 的 CI 阻塞決策

2026-12-21，`FV1-EXECUTION-TOOLS-DEV-3-UNBLOCK-PLANNING-DECISION`，`Antigravity` 提案，`Codex` 審查。

## 決策與父任務處置

父任務 `FV1-EXECUTION-TOOLS-DEV-3`（[PR #316](https://github.com/ajoe734/travel-ai-platform/pull/316)，候選 `8a920bfe2a3c1fe66858f276f51e412686834bfb`，分支 `codex/fv1-execution-tools-dev-3`，基線 `f8e4962b6d3b697ebe5066bcfba9282c88c42a6c`）並無待裁決的產品或契約決策。該候選僅異動原 `write_scopes` 的 2 份檔案：

- [`services/conversations/agent.py`](https://github.com/ajoe734/travel-ai-platform/blob/8a920bfe2a3c1fe66858f276f51e412686834bfb/services/conversations/agent.py)（+252 行）
- [`tests/full_v1/booking/test_agent_orchestration.py`](https://github.com/ajoe734/travel-ai-platform/blob/8a920bfe2a3c1fe66858f276f51e412686834bfb/tests/full_v1/booking/test_agent_orchestration.py)（+310 行）

維持既有 UCV-05 / ADR 0007–0009 設計不變：文字與語音共用唯一 Travel Agent 編排入口 `services/conversations/agent.py:run_turn`，模型回傳後全路徑重讀可信快照、TX1 鎖內以 `database_now` 重驗原批准／報價／商家授權、撤權或租期耗盡零外送、`PENDING` 保持等待、`UNKNOWN` 僅查原 `business_operation_key`、TX2 原子回寫 `TOOL_RECEIPT` 與 `Thread.ToolResult`。該候選已取得 `Antigravity` 同版獨審核准，且 push 與 PR 兩組 hosted DB 檢查（`db-repository-tests`、`db-migration-lifecycle`）皆通過。母卡 `FV1-EXECUTION-TOOLS` 保留售後工具擴充（依 [#321](https://github.com/ajoe734/travel-ai-platform/pull/321) 與 [#334](https://github.com/ajoe734/travel-ai-platform/pull/334) 順序）、真實渠道接線與外部驗收責任。

明確範圍切分（scope cut）：

1. **不擴充父任務範圍**：不將 `connectors/voice_gateway/boundary.py`、`connectors/idempotency.py` 或 `tests/full_v1/voice/gateway_contract/` 加入 `FV1-EXECUTION-TOOLS-DEV-3` 的 `write_scopes`，亦不改動 PR #316 候選 `8a920bfe2a3c1fe66858f276f51e412686834bfb`。
2. **不併入 `FV1-VOICE-GATEWAY-DEV-2`（PR #327）**：該卡（[`7d01ca73567c37ca6b522def833a0708b1cf8001`](https://github.com/ajoe734/travel-ai-platform/pull/327)）禁止改寫 `connectors/voice_gateway`，與 `origin/dev`（`13ddc093a2ac2abb2fcf60b935d97b6ca831f53b`）在 `connectors/` 與 `tests/full_v1/voice/gateway_contract/` 零差異，不能據此解除本阻塞。
3. **併同既有同源阻塞單一分流**：本阻塞與姊妹解阻單 [PR #325](https://github.com/ajoe734/travel-ai-platform/pull/325)（`FV1-IMPROVEMENT-COST-DEV-UNBLOCK-PLANNING-DECISION`）、[PR #328](https://github.com/ajoe734/travel-ai-platform/pull/328)（`FV1-INTEGRATE-THREAD-DEV-2-UNBLOCK-PLANNING-DECISION`）、[PR #329](https://github.com/ajoe734/travel-ai-platform/pull/329)（`FV1-RECOVERY-CANARY-DEV-4-UNBLOCK-PLANNING-DECISION`）及母卡解阻單 [PR #334](https://github.com/ajoe734/travel-ai-platform/pull/334)（`FV1-EXECUTION-TOOLS-UNBLOCK-PLANNING-DECISION`）源自同一個 `#293` 語音冪等回歸。請 Supervisor 核對平行寫入衝突後，指定單一共用修復任務交給 `#293` 原 owner `Codex2`（或指定唯一寫入者），配獨立 reviewer 與明確 `write_scopes`。
4. **父任務保持 `blocked`**：本文件合併本身不解除父任務 CI 失敗。在共用修復合入 `dev` 前，`FV1-EXECUTION-TOOLS-DEV-3` 維持 `blocked`、`waiting_for=Codex2` 與既有已審候選 `8a920bfe2a3c1fe66858f276f51e412686834bfb`。

共用修復合入 `dev` 後的具體解阻下一步：

- **路徑 A（head 不變）**：由 Supervisor／GitHub bus 針對**含修復的最新 `dev` 基底**重新產生 PR #316 的合併測試（不可只重跑舊合併快照），核對 head 仍為 `8a920bfe2a3c1fe66858f276f51e412686834bfb`。待 `validate`、`db-repository-tests`、`db-migration-lifecycle` 皆通過且機器紀錄同版 CI 成功後，由 Chair 依 `resume_basis=candidate_ci_recovered` 恢復整合流程、另記 merge SHA，完成後再由母卡 `FV1-EXECUTION-TOOLS`（見 [PR #334](https://github.com/ajoe734/travel-ai-platform/pull/334)）接回 `services/conversations/agent.py:run_turn`。
- **路徑 B（必須推進 head）**：由原 owner `Codex` 依 candidate lifecycle 重開，在 `codex/fv1-execution-tools-dev-3` 執行 `git merge origin/dev`（禁止 rebase／amend／force push），重跑 booking／execution／契約測試、`validate_repository.py` 與 `git diff --check` 後普通推送，取得新版獨立審查與同版 hosted CI，再合併並回接 `FV1-EXECUTION-TOOLS`。

## 共用修復邊界（供 Supervisor 分流）

依 [語音契約](../../../docs/sd/voice-gateway-boundary.md)，重播操作須先核對收據與授權，再比較 payload hash。[#293](https://github.com/ajoe734/travel-ai-platform/pull/293)（`1dbf643a28e55589a0f5045e8d89895780e98595`，父提交 `427bb8da38efb9d190d3ba1c6d9bd6667fc0f046`）於 [connectors/idempotency.py](../../../connectors/idempotency.py) 的 `IdempotencyStore.update_result`（第 208–231 行，特別是第 228–230 行）新增邏輯：只要回傳結果帶有非空 `external_reference`，便會覆寫 `record.external_reference`。

然而在 [connectors/voice_gateway/boundary.py](../../../connectors/voice_gateway/boundary.py) 中：

- 派送前以內部 `execution_ref`（`exec_*`，第 1649 行）登記 `record_dispatch`（第 1844 行）與 `_reserve_dispatch_receipt`（第 1854 行）。
- 4 處 `self._idempotency.update_result(...)` 呼叫點（第 1942、1998、2080、2105 行）均傳入 `_to_operation_result(..., observed_at)`（第 286–315 行），其 `external_reference` 會被設為 `result.operation_ref`。
- 重播時 `_handle_tool_proposal`（第 1667–1671 行）直接以 `existing.external_reference`（已被覆寫為 `operation_ref`）查詢 `self._dispatch_receipts`，未經別名解析（對照 `get_operation_receipt` 第 795–830 行），因此在進入 `_ensure_receipt_authority`（第 1674 行）、`BUSINESS_KEY_CONFLICT` payload hash 比對（第 1683–1687 行）及收據／`call_id` 綁定檢查（第 1689、1701 行）前，便提早拋出 `OperationConflictError("RECEIPT_MISSING", ...)`。

修復要求與禁止捷徑：

- 必須讓語音重播路徑保留穩定的 `execution_ref` 派送收據索引與別名解析（核對第 795–830 行、第 1667–1701 行及第 1942／1998／2080／2105 行 4 處更新點），同時維持結果與別名可查核。
- 必須保留 [connectors/providers/controlled.py](../../../connectors/providers/controlled.py)（第 182、214、217 行）使用供應商權威 `external_reference` 進行 `lookup` 的既有語意，並核對 [connectors/mocks/operations.py](../../../connectors/mocks/operations.py)（第 124、139 行）與 [connectors/mocks/ota_delayed_publication.py](../../../connectors/mocks/ota_delayed_publication.py)（第 265 行）。
- **禁止**：全域回退 `#293`、修改 `business_operation_key`、略過 `_ensure_receipt_authority`／payload hash／`call_id` 綁定驗證，或真缺收據時自動重派。
- **必要回歸**：`tests/full_v1/voice/gateway_contract`（成功／`UNKNOWN` 重播不重派、異內容衝突 `BUSINESS_KEY_CONFLICT`、跨租戶／目錄／會話／grant 拒絕、真缺收據仍回 `RECEIPT_MISSING`）以及 `tests/full_v1/connectors/test_controlled_provider_adapter.py`。

## 父任務狀態更新說明

本 worker 嘗試執行 `ai-status.sh note FV1-EXECUTION-TOOLS-DEV-3 ...` 時被系統跨卡 fence 拒絕（退出碼 `1`，輸出：`Dispatched worker cannot mutate a different task`）。

請 Supervisor：

1. 代為更新 `FV1-EXECUTION-TOOLS-DEV-3` 的 `next`，指明已由本決策確認無產品／契約決策缺口、維持候選 `8a920bfe2a3c1fe66858f276f51e412686834bfb` 與 PR #316，並等待 `Codex2`（或指定唯一寫入者）完成共用 `#293` 修復後依路徑 A／B 恢復（保持 `<= 4000` 字元）。
2. 在本 helper 任務經 `apply_unblock_parent_resolution` 結案時，務必明確指定 `PARENT_STATUS=blocked` 與 `PARENT_WAITING_FOR=Codex2`，避免在共用修復合入 `dev` 前過早解除父任務阻塞。

## 驗收與重現證據表（`AI_COLLABORATION_GUIDE.md` §0.7）

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| 透過正式規劃文件解決或分流缺決策（Acceptance 1） | PR #316 僅異動 `services/conversations/agent.py`（+252）與 `tests/full_v1/booking/test_agent_orchestration.py`（+310）；`13ddc093..8a920bfe` 與 `13ddc093..7d01ca73`（PR #327）在 `connectors/` 與 `tests/full_v1/voice/gateway_contract/` 皆零差異；`8a920bfe` 已獲 `Antigravity` 同版獨審核准 | 純規劃分流，無產品碼修改。PR #316 兩組 DB 與 migration 皆成功，僅 `validate` 因 `#293` 語音回歸失敗 | `git diff --stat 13ddc093a2ac2abb2fcf60b935d97b6ca831f53b..8a920bfe2a3c1fe66858f276f51e412686834bfb -- connectors tests/full_v1/voice/gateway_contract`（空輸出，exit 0）；`git diff --stat f8e4962b6d3b697ebe5066bcfba9282c88c42a6c..8a920bfe2a3c1fe66858f276f51e412686834bfb`（2 檔，exit 0）；`git diff --stat 13ddc093a2ac2abb2fcf60b935d97b6ca831f53b..7d01ca73567c37ca6b522def833a0708b1cf8001 -- connectors tests/full_v1/voice/gateway_contract`（空輸出，exit 0）。Hosted CI：PR `db-repository-tests` [156524411043](https://github.com/ajoe734/travel-ai-platform/actions/runs/50724602592/job/156524411043) SUCCESS；Push `db-repository-tests` [156524395485](https://github.com/ajoe734/travel-ai-platform/actions/runs/50724597503/job/156524395485) SUCCESS；PR `db-migration-lifecycle` [156524411337](https://github.com/ajoe734/travel-ai-platform/actions/runs/50724602592/job/156524411337) SUCCESS；Push `db-migration-lifecycle` [156524394899](https://github.com/ajoe734/travel-ai-platform/actions/runs/50724597503/job/156524394899) SUCCESS；PR `validate` [156524411214](https://github.com/ajoe734/travel-ai-platform/actions/runs/50724602592/job/156524411214) FAILURE；Push `validate` [156524395303](https://github.com/ajoe734/travel-ai-platform/actions/runs/50724597503/job/156524395303) FAILURE | 本機未重跑 PostgreSQL、瀏覽器、真實供應商／渠道或部署；PR #316 `validate` 仍紅燈，待共用修復合入 `dev` 後以新基底重驗 |
| 記錄決策、範圍切分或明確後續（Acceptance 2） | `connectors/idempotency.py:208-231`（第 228–230 行）、`connectors/voice_gateway/boundary.py:286-315,795-830,1649,1667-1701,1844,1854,1942,1998,2080,2105`、`connectors/providers/controlled.py:182,214,217`、`connectors/mocks/operations.py:124,139`、`connectors/mocks/ota_delayed_publication.py:265` | 隔離重現：`427bb8da` 為 56 過（exit 0）；`1dbf643a`、`13ddc093`、`8a920bfe` 皆 1 failure + 23 errors（exit 1）；單一最小案例 `test_operation_isolation_and_payload_conflict`（第 421 行）預期 `BUSINESS_KEY_CONFLICT` 實得 `RECEIPT_MISSING`（exit 1）；僅將 `427bb8da:connectors/idempotency.py` 置換進匯出的 `8a920bfe` 即恢復 56 過（exit 0）。此為定位證據，非產品修復 | Python 3.12.3，執行下方隔離 `mktemp -d` 指令（`python3 -B -m unittest discover -s tests/full_v1/voice/gateway_contract`）；4 個 commit、單一最小案例與 swap 結果皆實際執行並核對退出碼 | 系統預設 Python 無 `pytest`，故以標準庫 `unittest` 重現；尚未交付 `connectors/` 程式碼修復，亦未執行 `test_controlled_provider_adapter.py` |
| 產生 task-scoped commit/push/PR 證據（Acceptance 3） | 僅新增本檔 `support/unblock/FV1-EXECUTION-TOOLS-DEV-3/FV1-EXECUTION-TOOLS-DEV-3-UNBLOCK-PLANNING-DECISION.md` | 純文件變更，無產品新舊版行為差異 | `python3 -B scripts/validate_repository.py`（exit 0）；`git diff --cached --check` 與 `git diff --check origin/dev...HEAD`（exit 0）。最終 `CANDIDATE_SHA`、`CANDIDATE_BRANCH` 與 PR URL 以本卡 handoff 紀錄為準 | 本 PR 的 hosted `validate` CI 若套用未修復的 `dev` 基線，仍將因 `#293` 失敗；由 GitHub bus／candidate lifecycle 紀錄，不繞過 CI |
| 以具體解阻下一步更新父任務（Acceptance 4） | 本檔「決策與父任務處置」與「父任務狀態更新說明」；release `orchestrator-e525edeb393da7d76b334586b340cbfa4fd2e0ac` 的 `apply_unblock_parent_resolution` 支援 `PARENT_STATUS` / `PARENT_WAITING_FOR` / `PARENT_NEXT` | 不適用（流程交接）。本 worker 嘗試對父卡執行 `note` 遭跨卡 fence 拒絕 | `AI_NAME=Antigravity "$STATUS_CLI" note FV1-EXECUTION-TOOLS-DEV-3 ...`（exit 1，`Dispatched worker cannot mutate a different task`） | 父任務 `next` 欄位更新與結案時維持 `PARENT_STATUS=blocked` / `PARENT_WAITING_FOR=Codex2`，需由 Supervisor／控制面執行 |

### 可獨立重跑的隔離重現指令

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
