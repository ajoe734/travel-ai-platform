# FV1-RECOVERY-CANARY-DEV-4 的 CI 阻塞決策

2026-12-21，`FV1-RECOVERY-CANARY-DEV-4-UNBLOCK-PLANNING-DECISION`，`Antigravity` 提案，`Codex` 審查。

## 決策與父任務處置

父任務 `FV1-RECOVERY-CANARY-DEV-4`（[PR #322](https://github.com/ajoe734/travel-ai-platform/pull/322)，候選 `84e91778d5002401bdd9344c135a0e41892c13be`，分支 `codex/fv1-recovery-canary-dev-4`，基線含 `#312`）並無待裁決的產品或量測口徑問題。該候選僅異動原 `write_scopes` 的 3 份檔案：

- [`services/ops/reconciliation_metrics.py`](https://github.com/ajoe734/travel-ai-platform/blob/84e91778d5002401bdd9344c135a0e41892c13be/services/ops/reconciliation_metrics.py)
- [`tests/full_v1/ops/test_reconciliation_metrics.py`](https://github.com/ajoe734/travel-ai-platform/blob/84e91778d5002401bdd9344c135a0e41892c13be/tests/full_v1/ops/test_reconciliation_metrics.py)
- [`tests/db/full_v1_recovery/test_reconciliation_metrics.py`](https://github.com/ajoe734/travel-ai-platform/blob/84e91778d5002401bdd9344c135a0e41892c13be/tests/db/full_v1_recovery/test_reconciliation_metrics.py)

維持既有設計不變：`measure_observations` / `measure_reconciliation` 唯讀委派 `ops_repository.assemble_trace`，連續 `UNKNOWN` 保留首次未知 `observed_at`、`PENDING` 只解除未知而不代表業務成功、缺值或時間矛盾整筆排除為不可判讀且不捏造零等待。投遞延遲、完整渠道演練與真實環境證據仍保留給母卡 `FV1-RECOVERY-CANARY`。

明確範圍切分（scope cut）：

1. **不擴充父任務範圍**：不將 `connectors/` 加入 `FV1-RECOVERY-CANARY-DEV-4` 的 `write_scopes`，亦不改動 PR #322 候選 `84e91778d5002401bdd9344c135a0e41892c13be`。
2. **不併入 `FV1-VOICE-GATEWAY-DEV-2`**：該卡明確禁止改寫 `connectors/voice_gateway`，不得把共用冪等／收據索引修復塞進該卡。
3. **與同源阻塞對齊分流**：本阻塞與姊妹解阻單 [PR #325](https://github.com/ajoe734/travel-ai-platform/pull/325)（`FV1-IMPROVEMENT-COST-DEV-UNBLOCK-PLANNING-DECISION`）及 [PR #318](https://github.com/ajoe734/travel-ai-platform/pull/318)（`FV1-INTEGRATE-THREAD-DEV-2`）源自同一個 `#293` 語音冪等回歸。請 Supervisor 先核對平行寫入衝突，指定單一共用修復任務交給 `#293` 原 owner `Codex2`，配獨立 reviewer 與明確 `write_scopes`。
4. **父任務保持 `blocked`**：本文件合併本身**不代表**父任務 CI 已恢復。即使共用修復 `#346`（`e6bb498621d2ebe87a4a95e8faa2c897306bafa0`）已合入 `origin/dev`，在 PR #322 自身依下方路徑 A／B 取得同版 CI 證據前，`FV1-RECOVERY-CANARY-DEV-4` 維持 `blocked`、`waiting_for=Codex2` 與既有已審候選 `84e91778d5002401bdd9344c135a0e41892c13be`（不代母卡驗收或重開）。

## 共用修復已合入與 PR #329 同步狀態（2026-12-21）

原阻塞母卡與 PR #329 的 `#293` 語音冪等回歸，已由 [PR #346](https://github.com/ajoe734/travel-ai-platform/pull/346)（`e6bb498621d2ebe87a4a95e8faa2c897306bafa0`，任務 `FV1-INTERACTION-DESIGN-DEV-2-UNBLOCK-MANUAL-UNBLOCK`，參考紀錄 [`FV1-INTERACTION-DESIGN-DEV-2-UNBLOCK-MANUAL-UNBLOCK.md`](../FV1-INTERACTION-DESIGN-DEV-2/FV1-INTERACTION-DESIGN-DEV-2-UNBLOCK-MANUAL-UNBLOCK.md)）合入 `origin/dev`：

- [connectors/idempotency.py](../../../connectors/idempotency.py)：`IdempotencyStore.update_result` 新增 keyword-only 參數 `update_external_reference: bool = False`，預設保留 `record.external_reference` 與 `created_count` 不變，使語音閘道維持 `execution_ref` 收據索引。
- [connectors/providers/controlled.py](../../../connectors/providers/controlled.py)：於 `ControlledProviderAdapter.dispatch` 與 `ControlledProviderAdapter.reconcile` 兩處顯式傳入 `update_external_reference=True`，保留供應商權威識別升級語意。
- [tests/full_v1/connectors/test_controlled_provider_adapter.py](../../../tests/full_v1/connectors/test_controlled_provider_adapter.py)：補上預設保留與 opt-in 更新的回歸測試。

本分支 `antigravity/fv1-recovery-canary-dev-4-unblock-planning-decision` 已自 PR #329 前版候選 `25a2629c6ac7ec202f1b2731ee6de5251eb16c48` 正常執行 `git merge --no-ff origin/dev`（含 `e6bb498621d2ebe87a4a95e8faa2c897306bafa0`，無衝突、無 rebase／force push），確認相對 `origin/dev` 差異仍僅本規劃文件一檔。

## 讀回保留的原生母卡欄位與 #322 自身驗收

續接前已透過 `ai-status.sh show` 讀回原生保存欄位，本輪不改寫、不覆蓋、不代驗收亦不代重開：

- 本卡（`FV1-RECOVERY-CANARY-DEV-4-UNBLOCK-PLANNING-DECISION`）原生保存欄位：
  - `resolved_parent_status`: `blocked`
  - `resolved_parent_waiting_for`: `Codex2`
  - `resolved_parent_next`: 保留 PR #322 候選 `84e91778d5002401bdd9344c135a0e41892c13be`，等待共用 `#293` 修復合入 `dev` 後依 lifecycle 同步、重驗、獨審、CI、合併並回接 `FV1-RECOVERY-CANARY`。
- 母卡（`FV1-RECOVERY-CANARY-DEV-4`）原生現況：
  - `status`: `blocked`、`waiting_for`: `Codex2`、`owner`: `Codex`、`reviewer`: `Antigravity`
  - `pr_url`: [PR #322](https://github.com/ajoe734/travel-ai-platform/pull/322)、`candidate_branch`: `codex/fv1-recovery-canary-dev-4`、`candidate_sha`: `84e91778d5002401bdd9344c135a0e41892c13be`、`reviewed_sha`: `84e91778d5002401bdd9344c135a0e41892c13be`、`ci_status`: `failure`。

本卡僅交回修復版本 `e6bb498621d2ebe87a4a95e8faa2c897306bafa0` 與下方 `#322` 原分支補驗方式，完整保留 PR #322 原 3 檔範圍與自身驗收責任。

## 共用修復合入 `dev` 後的具體解阻下一步（交回母卡）

因 `84e91778d5002401bdd9344c135a0e41892c13be` 基於修復前的 `13ddc093a2ac2abb2fcf60b935d97b6ca831f53b`，其 `push` 事件 CI 測試的是未含 `#346` 的舊樹本身，即使 `dev` 已合入 `e6bb498621d2ebe87a4a95e8faa2c897306bafa0` 仍會維持紅燈；只有 `pull_request` 事件的 merge-commit 重跑才會合入修復後的 `dev`。請依 lifecycle 擇一接續：

- **路徑 A（head 維持 `84e91778d5002401bdd9344c135a0e41892c13be`）**：若 Supervisor／GitHub bus 接受僅以含 `e6bb498621d2ebe87a4a95e8faa2c897306bafa0` 最新 `dev` 基底重產生的 PR #322 `pull_request` 合併測試（不可只重跑舊合併快照），核對 `validate`、`db-repository-tests`、`db-migration-lifecycle` 皆通過且機器紀錄同版 CI 成功後，由 Chair 依 `resume_basis=candidate_ci_recovered` 恢復流程、另記 merge SHA 並回接 `FV1-RECOVERY-CANARY`。
- **路徑 B（推進原分支 `codex/fv1-recovery-canary-dev-4` 以取得 `push` 與 `pull_request` 全綠）**：由原 owner `Codex` 依 candidate lifecycle 在既有分支 `codex/fv1-recovery-canary-dev-4` 執行普通 `git fetch origin && git merge origin/dev`（含 `e6bb498621d2ebe87a4a95e8faa2c897306bafa0`，禁止 rebase／amend／force push），確認相對 `origin/dev` 差異仍僅原 3 檔，補跑 ops 專項／回歸、ENG-09 與 `validate_repository.py` 後普通推送至 PR #322，交 `Antigravity` 進行新 SHA 獨審並等待 hosted `validate`、`db-repository-tests`、`db-migration-lifecycle` 全綠，合併後回接 `FV1-RECOVERY-CANARY`。

## 共用修復邊界（供 Supervisor 分流）

依 [語音契約](../../../docs/sd/voice-gateway-boundary.md)，重播操作須先核對收據與授權，再比較 payload hash。[#293](https://github.com/ajoe734/travel-ai-platform/pull/293)（`1dbf643a28e55589a0f5045e8d89895780e98595`，父提交 `427bb8da38efb9d190d3ba1c6d9bd6667fc0f046`）於 [connectors/idempotency.py](../../../connectors/idempotency.py) 的 `IdempotencyStore.update_result`（第 208–231 行，特別是第 228–230 行）新增邏輯：只要回傳結果帶有非空 `external_reference`，便會覆寫 `record.external_reference`。

然而在 [connectors/voice_gateway/boundary.py](../../../connectors/voice_gateway/boundary.py) 中：

- 派送前以 `execution_ref` 登記 `record_dispatch`（第 1844 行）與 `_reserve_dispatch_receipt`（第 1854 行）。
- 4 處 `self._idempotency.update_result(...)` 呼叫點（第 1942、1998、2080、2105 行）均傳入 `_to_operation_result(..., observed_at)`（第 286–315 行），其 `external_reference` 會被設為 `result.operation_ref`。
- 重播時第 1667–1671 行以 `existing.external_reference`（已被覆寫為 `operation_ref`）查 `self._dispatch_receipts`，因此在進入 `_ensure_receipt_authority`（第 1674 行）或 `BUSINESS_KEY_CONFLICT` 比對（第 1683–1687 行）前，便提早拋出 `OperationConflictError("RECEIPT_MISSING", ...)`。

修復要求與禁止捷徑：

- 必須讓上述 4 處語音更新入口保留原本以 `execution_ref` 建立的派送收據索引，同時維持結果與別名可查核。
- 必須保留 [connectors/providers/controlled.py](../../../connectors/providers/controlled.py)（第 182、214、217 行）使用供應商權威 `external_reference` 進行 `lookup` 的既有語意，並核對 [connectors/mocks/operations.py](../../../connectors/mocks/operations.py)（第 124、139 行）與 [connectors/mocks/ota_delayed_publication.py](../../../connectors/mocks/ota_delayed_publication.py)（第 265 行）。
- **禁止**：全域回退 `#293`、修改 `business_operation_key`、略過 `_ensure_receipt_authority` 授權／歸屬驗證，或缺收據時自動重派。
- **必要回歸**：`tests/full_v1/voice/gateway_contract`（含成功／`UNKNOWN` 重播不重派、異內容衝突 `BUSINESS_KEY_CONFLICT`、跨租戶／目錄／會話拒絕、真缺收據仍回 `RECEIPT_MISSING`）以及 `tests/full_v1/connectors/test_controlled_provider_adapter.py`（供應商查核與快照還原）。

## 父任務狀態更新說明

本 worker 具 `ORCH_DISPATCH_TASK_ID=FV1-RECOVERY-CANARY-DEV-4-UNBLOCK-PLANNING-DECISION`，執行 `ai-status.sh note FV1-RECOVERY-CANARY-DEV-4 ...` 被系統 fence 拒絕（退出碼 1：`Dispatched worker cannot mutate a different task`）。

請 Supervisor：

1. 維持本卡既有原生欄位 `resolved_parent_status=blocked`、`resolved_parent_waiting_for=Codex2`、`resolved_parent_next` 不被本 worker 覆寫；待 PR #329 經 `Codex` 獨審並合入 `dev` 後，依本文件交回的修復版本 `e6bb498621d2ebe87a4a95e8faa2c897306bafa0` 與路徑 A／B 更新 `FV1-RECOVERY-CANARY-DEV-4` 的後續執行指示。
2. 不得由本 helper 代 `FV1-RECOVERY-CANARY-DEV-4` 執行驗收、代為重開或宣稱 PR #322 已通過。

## 驗收與重現證據表（`AI_COLLABORATION_GUIDE.md` §0.7）

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| 透過正式規劃文件解決或分流缺決策（Acceptance 1） | PR #322 僅異動 `services/ops/reconciliation_metrics.py`、`tests/full_v1/ops/test_reconciliation_metrics.py`、`tests/db/full_v1_recovery/test_reconciliation_metrics.py`；`13ddc09..84e91778` 在 `connectors/` 與 `tests/full_v1/voice/gateway_contract/` 無差異；`measure_reconciliation` 設計已由 `Antigravity` 同版核准；共用 `#293` 回歸已由 PR #346（`e6bb498621d2ebe87a4a95e8faa2c897306bafa0`）修復 | 純規劃分流，無產品碼修改。PR #322 同版 `84e91778d5002401bdd9344c135a0e41892c13be` 已通過兩組 DB 與 migration，僅 `validate` 因 `#293` 語音回歸失敗；本 PR 前版 `25a2629` 亦為 `validate` 24 failed / 3511 passed（PR [156553077546](https://github.com/ajoe734/travel-ai-platform/actions/runs/50733666310/job/156553077546)、Push [156553003895](https://github.com/ajoe734/travel-ai-platform/actions/runs/50733642326/job/156553003895)），DB 與 migration 全過 | `git diff --stat 13ddc09..84e91778d5002401bdd9344c135a0e41892c13be -- connectors tests/full_v1/voice/gateway_contract`（空輸出，exit 0）。PR #322 Hosted CI：`db-repository-tests` [156531493252](https://github.com/ajoe734/travel-ai-platform/actions/runs/50726835369/job/156531493252)／[156531476022](https://github.com/ajoe734/travel-ai-platform/actions/runs/50726829943/job/156531476022) SUCCESS；`db-migration-lifecycle` [156531493505](https://github.com/ajoe734/travel-ai-platform/actions/runs/50726835369/job/156531493505)／[156531475912](https://github.com/ajoe734/travel-ai-platform/actions/runs/50726829943/job/156531475912) SUCCESS；`validate` [156531493565](https://github.com/ajoe734/travel-ai-platform/actions/runs/50726835369/job/156531493565)／[156531475711](https://github.com/ajoe734/travel-ai-platform/actions/runs/50726829943/job/156531475711) FAILURE | 本機未重跑 PostgreSQL、瀏覽器、真實供應商或部署；PR #322 需依路徑 A／B 取得含 `e6bb4986` 後的同版 CI |
| 記錄決策、範圍切分或明確後續（Acceptance 2） | `connectors/idempotency.py`、`connectors/providers/controlled.py`、`tests/full_v1/connectors/test_controlled_provider_adapter.py`（已由 PR #346 `e6bb498621d2ebe87a4a95e8faa2c897306bafa0` 合入 `origin/dev`）；`connectors/voice_gateway/boundary.py:286-315,1667-1687,1844,1854,1942,1998,2080,2105` | 前版 `25a2629`（基於 `13ddc09`）隔離重現：`427bb8d` 56 過（exit 0）；`1dbf643`/`13ddc09`/`84e91778` 皆 1 failure + 23 errors（exit 1）；`test_operation_isolation_and_payload_conflict` 預期 `BUSINESS_KEY_CONFLICT` 實得 `RECEIPT_MISSING`。→ 合併含 `e6bb4986` 的 `origin/dev` 後：專項 `gateway_contract` + `test_controlled_provider_adapter.py` 83 passed（155 subtests，exit 0）；完整非 DB `pytest tests --ignore=tests/db` 3536 passed（885 subtests，exit 0） | Python 3.12.3（`/tmp/fvenv/bin/python`，pytest 9.2.0）、Node v24.22.3：`PYTHONDONTWRITEBYTECODE=1 /tmp/fvenv/bin/python -m pytest tests/full_v1/voice/gateway_contract tests/full_v1/connectors/test_controlled_provider_adapter.py -v`（exit 0，83 passed / 2 warnings / 155 subtests）；`PYTHONDONTWRITEBYTECODE=1 /tmp/fvenv/bin/python -m pytest tests --ignore=tests/db -q`（exit 0，3536 passed / 1392 warnings / 885 subtests）；`python3 -B scripts/eng09_preflight.py --env-file .env.example --example`（exit 0）；`python3 -B scripts/check_secret_hygiene.py`（exit 0）；`python3 -B -m py_compile db/migrate.py db/seeds/load_fixtures.py`（exit 0）；`python3 -B -m compileall -q db/repository services connectors scripts`（exit 0）；`node tests/workbench_frontend_test.cjs`（exit 0，11/11）；`node tests/prototype-regression.cjs`（exit 0，18/18）；`python3 -B scripts/full_v1_inventory.py`（exit 0）；`python3 -B -m unittest discover -s tests/full_v1/inventory -v`（exit 0，11/11） | 本機 `PYTHONDONTWRITEBYTECODE=1 /tmp/fvenv/bin/python -m pytest tests/db -q` 為 39 passed、1015 skipped（15 warnings，exit 0；因本 VM 未設 `DATABASE_URL`／`ENG02_ADMIN_DATABASE_URL` 且禁啟 Docker Compose，**未認定 PostgreSQL 通過**） |
| 產生 task-scoped commit/push/PR 證據（Acceptance 3） | 正常合併 `origin/dev`（`e6bb498621d2ebe87a4a95e8faa2c897306bafa0`）後，相對 `origin/dev` 僅新增本檔 `support/unblock/FV1-RECOVERY-CANARY-DEV-4/FV1-RECOVERY-CANARY-DEV-4-UNBLOCK-PLANNING-DECISION.md` | 純文件變更，無產品碼改動；合併後補齊原失敗 ENG-09 與非 DB 回歸通過證據 | `git diff --name-status origin/dev...HEAD`（僅本單一規劃檔，exit 0）；`python3 -B scripts/validate_repository.py`（exit 0，12 原始檔、1097 連結、5 JS）；`git diff --check origin/dev...HEAD`（exit 0）。最終 `CANDIDATE_SHA`、`CANDIDATE_BRANCH` 與 PR #329 以本卡 handoff 紀錄為準 | 新候選的 PR #329 hosted `validate`、`db-repository-tests`、`db-migration-lifecycle` 為 **pending**，待推送／handoff 後由 GitHub bus 收錄結果 |
| 以具體解阻下一步更新父任務（Acceptance 4） | 本檔「讀回保留的原生母卡欄位與 #322 自身驗收」、「共用修復合入 `dev` 後的具體解阻下一步（交回母卡）」與「父任務狀態更新說明」 | 不適用（流程交接）。已讀回原生母卡與本卡 `resolved_parent_*` 欄位並維持不覆蓋；本 worker 受跨卡 fence 限制，不直接寫入 `FV1-RECOVERY-CANARY-DEV-4` | `ai-status.sh show FV1-RECOVERY-CANARY-DEV-4` 與 `show FV1-RECOVERY-CANARY-DEV-4-UNBLOCK-PLANNING-DECISION`（exit 0）；前輪跨卡寫入測試 `note FV1-RECOVERY-CANARY-DEV-4`（exit 1，`Dispatched worker cannot mutate a different task`） | PR #329 合入 `dev` 後由 Supervisor／Chair 將 `e6bb4986` 修復版本與路徑 A／B 交回母卡；本卡不代母卡驗收或重開 |

### 可獨立重跑的隔離重現指令

```bash
d=$(mktemp -d)
trap 'rm -rf "$d"' EXIT
for rev in 427bb8d 1dbf643 13ddc09 84e91778d5002401bdd9344c135a0e41892c13be; do
  mkdir "$d/$rev"
  git archive "$rev" connectors tests/full_v1/voice/gateway_contract specs docs/sd | tar -xf - -C "$d/$rev"
  echo "=== REV $rev ==="
  (cd "$d/$rev" && python3 -m unittest discover -s tests/full_v1/voice/gateway_contract) 2>&1 | tail -n 10
  echo "REV $rev exit=${PIPESTATUS[0]}"
done
(cd "$d/84e91778d5002401bdd9344c135a0e41892c13be" && python3 -m unittest tests.full_v1.voice.gateway_contract.test_dual_catalog_isolation.DualCatalogIsolationTest.test_operation_isolation_and_payload_conflict)
echo "SINGLE exit=$?"
git show 427bb8d:connectors/idempotency.py > "$d/84e91778d5002401bdd9344c135a0e41892c13be/connectors/idempotency.py"
echo "=== REV 84e91778 WITH 427bb8d idempotency.py ==="
(cd "$d/84e91778d5002401bdd9344c135a0e41892c13be" && python3 -m unittest discover -s tests/full_v1/voice/gateway_contract) 2>&1 | tail -n 10
echo "SWAP exit=${PIPESTATUS[0]}"
```
