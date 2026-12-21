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
4. **父任務保持 `blocked`**：本文件合併本身**不代表**父任務 CI 已恢復。在共用修復合入 `dev` 前，`FV1-RECOVERY-CANARY-DEV-4` 維持 `blocked`、`waiting_for=Codex2` 與既有已審候選 `84e91778d5002401bdd9344c135a0e41892c13be`。

共用修復合入 `dev` 後的具體解阻下一步：

- **路徑 A（head 不變）**：由 Supervisor／GitHub bus 針對**含修復的最新 `dev` 基底**重新產生 PR #322 的合併測試（不可只重跑舊合併快照），核對 head 仍為 `84e91778d5002401bdd9344c135a0e41892c13be`。待 `validate`、`db-repository-tests`、`db-migration-lifecycle` 皆通過且機器紀錄同版 CI 成功後，由 Chair 依 `resume_basis=candidate_ci_recovered` 恢復流程、另記 merge SHA 並回接 `FV1-RECOVERY-CANARY`。
- **路徑 B（必須推進 head）**：由原 owner `Codex` 依 candidate lifecycle 重開，在 `codex/fv1-recovery-canary-dev-4` 執行 `git merge origin/dev`（禁止 rebase／force push），重跑 ops／DB／倉庫檢查後普通推送，取得新版獨立審查與同版 hosted CI，再合併並回接 `FV1-RECOVERY-CANARY`。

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

1. 代為更新 `FV1-RECOVERY-CANARY-DEV-4` 的 `next`，指明已由本決策確認無量測口徑缺口、維持候選 `84e91778d5002401bdd9344c135a0e41892c13be` 與 PR #322，並等待 `Codex2` 完成共用 `#293` 修復後依路徑 A／B 恢復。
2. 在本 helper 任務經 `apply_unblock_parent_resolution` 結案時，務必維持 `PARENT_STATUS=blocked` 與 `PARENT_WAITING_FOR=Codex2`，避免過早解除父任務阻塞。

## 驗收與重現證據表（`AI_COLLABORATION_GUIDE.md` §0.7）

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| 透過正式規劃文件解決或分流缺決策（Acceptance 1） | PR #322 僅異動 `services/ops/reconciliation_metrics.py`、`tests/full_v1/ops/test_reconciliation_metrics.py`、`tests/db/full_v1_recovery/test_reconciliation_metrics.py`；`13ddc09..84e91778` 在 `connectors/` 與 `tests/full_v1/voice/gateway_contract/` 無差異；`measure_reconciliation` 設計已由 `Antigravity` 同版核准 | 純規劃分流，無產品碼修改。PR #322 同版 `84e91778d5002401bdd9344c135a0e41892c13be` 已通過兩組 DB 與 migration，僅 `validate` 因 `#293` 語音回歸失敗 | `git diff --stat 13ddc09..84e91778d5002401bdd9344c135a0e41892c13be -- connectors tests/full_v1/voice/gateway_contract`（空輸出，exit 0）。Hosted CI：PR `db-repository-tests` [156531493252](https://github.com/ajoe734/travel-ai-platform/actions/runs/50726835369/job/156531493252) SUCCESS（1040 passed）；Push `db-repository-tests` [156531476022](https://github.com/ajoe734/travel-ai-platform/actions/runs/50726829943/job/156531476022) SUCCESS（1040 passed）；PR `db-migration-lifecycle` [156531493505](https://github.com/ajoe734/travel-ai-platform/actions/runs/50726835369/job/156531493505) SUCCESS；Push `db-migration-lifecycle` [156531475912](https://github.com/ajoe734/travel-ai-platform/actions/runs/50726829943/job/156531475912) SUCCESS；PR `validate` [156531493565](https://github.com/ajoe734/travel-ai-platform/actions/runs/50726835369/job/156531493565) FAILURE；Push `validate` [156531475711](https://github.com/ajoe734/travel-ai-platform/actions/runs/50726829943/job/156531475711) FAILURE | 本機未重跑 PostgreSQL、瀏覽器、真實供應商或部署；PR #322 `validate` 仍紅燈，待共用修復合入 `dev` 後以新基底重驗 |
| 記錄決策、範圍切分或明確後續（Acceptance 2） | `connectors/idempotency.py:208-231`（第 228–230 行）、`connectors/voice_gateway/boundary.py:286-315,1667-1687,1844,1854,1942,1998,2080,2105`、`connectors/providers/controlled.py:182,214,217`、`connectors/mocks/operations.py:124,139`、`connectors/mocks/ota_delayed_publication.py:265` | 隔離重現：`427bb8d` 為 56 過（exit 0）；`1dbf643`、`13ddc09`、`84e91778` 皆 1 failure + 23 errors（exit 1）；單一最小案例 `test_operation_isolation_and_payload_conflict`（第 421 行）預期 `BUSINESS_KEY_CONFLICT` 實得 `RECEIPT_MISSING`（exit 1）；僅將 `427bb8d:connectors/idempotency.py` 置換進匯出的 `84e91778` 即恢復 56 過（exit 0）。此為定位證據，非產品修復 | Python 3.12.3，見下方隔離 `mktemp -d` 重現指令（使用 `python3 -m unittest discover -s tests/full_v1/voice/gateway_contract`）；4 個 commit 與 swap 結果均實際執行並驗證退出碼 | 本機無 `pytest`（`No module named pytest`），故改用標準庫 `unittest` 重現；尚未交付 `connectors/` 程式碼修復，亦未執行 `test_controlled_provider_adapter.py` |
| 產生 task-scoped commit/push/PR 證據（Acceptance 3） | 僅新增本檔 `support/unblock/FV1-RECOVERY-CANARY-DEV-4/FV1-RECOVERY-CANARY-DEV-4-UNBLOCK-PLANNING-DECISION.md` | 純文件變更，無產品新舊版行為差異 | `python3 scripts/validate_repository.py`（exit 0，12 原始檔、連結與 5 JS 通過）；`git diff --check origin/dev...HEAD`（exit 0）。最終 `CANDIDATE_SHA`、`CANDIDATE_BRANCH` 與 PR URL 以本卡 handoff 紀錄為準 | 本 PR 的 hosted CI 若套用未修復的 `dev` 基線，仍可能因 `#293` 在 `validate` 失敗；由 GitHub bus／candidate lifecycle 紀錄，不繞過 CI |
| 以具體解阻下一步更新父任務（Acceptance 4） | 本檔「決策與父任務處置」與「父任務狀態更新說明」；Release `orchestrator-e525edeb393da7d76b334586b340cbfa4fd2e0ac` 的 `apply_unblock_parent_resolution` 支援 `PARENT_STATUS` / `PARENT_WAITING_FOR` | 不適用（流程交接）。本 worker 嘗試對父卡執行 `note` 遭跨卡 fence 拒絕 | `AI_NAME=Antigravity "$AI_STATUS" note FV1-RECOVERY-CANARY-DEV-4 "cross-task fence check"`（exit 1，`Dispatched worker cannot mutate a different task`） | 父任務 `next` 欄位更新與結案時維持 `PARENT_STATUS=blocked` / `PARENT_WAITING_FOR=Codex2`，需由 Supervisor／控制面執行 |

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
