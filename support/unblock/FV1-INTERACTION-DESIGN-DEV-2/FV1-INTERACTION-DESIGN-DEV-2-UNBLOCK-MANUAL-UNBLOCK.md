# FV1-INTERACTION-DESIGN-DEV-2 阻塞定位與修復紀錄

## 阻塞診斷摘要

- 父卡：`FV1-INTERACTION-DESIGN-DEV-2`（owner：`Codex2`、reviewer：`Codex`、status：`blocked`、`depends_on: []`）。
- 父卡鎖定候選：`62a3f4519a32b649f8529a39dffef5d2da983187`（分支 `codex2/fv1-interaction-design-dev-2`、[PR #320](https://github.com/ajoe734/travel-ai-platform/pull/320)，base 為 `dev`，merge-base 為 `aca588979459d56cce566f690c4edcae1969a5d7`）。差異僅兩份文件：`docs/ux/unified-conversation/application-review.md` 與 `docs/ux/unified-conversation/interaction-evidence.md`，已獲 `Codex` 同 SHA 獨審核准。
- Hosted CI 結果：PR #320 的 `db-migration-lifecycle` 與 `db-repository-tests` 在 `pull_request`（run `50727326669`）及 `push`（run `50727318399`）皆為 `SUCCESS`；唯獨 `validate` 雙雙 `FAILURE`（job `156533042135` / `156533017295`），結果為 `24 failed, 3511 passed`（exit 1）。
- 失敗根因（不在 PR #320 寫入範圍內，源自 `origin/dev` 基線 `13ddc093a2ac2abb2fcf60b935d97b6ca831f53b` 已合入的 PR #293 / `1dbf643a28e55589a0f5045e8d89895780e98595`，原卡 `FV1-CAPABILITY-PROVIDERS` 已 `done`）：
  - `connectors/idempotency.py` 的 `IdempotencyStore.update_result` 在 `#293` 中改為只要 `result.external_reference` 為非空白字串即無條件覆寫 `record.external_reference`（原 `13ddc093` 第 228–230 行）。
  - `connectors/voice_gateway/boundary.py` 仰賴 `#293` 之前的預設契約：首次派送以內部 `execution_ref`（`exec_<uuid>`）作為 `external_reference` 寫入 `record_dispatch`（第 1844 行），並以 `(tenant_id, catalog_id, existing.external_reference)` 查詢 `self._dispatch_receipts`（第 1667–1671 行）。後續呼叫 `update_result` 傳入 `_to_operation_result(result, observed_at)`（第 1942、1998、2080、2105 行）時，`result.external_reference` 載有 `operation_ref` 或 `correlation_ref`，覆寫掉原本的 `execution_ref`，導致後續所有重用／重連／逾時查核在 `_handle_tool_proposal`（第 1671 行）拋出 `OperationConflictError("RECEIPT_MISSING", "cached receipt missing for reused operation")`。
  - 盤點倉庫內所有 `IdempotencyStore.update_result` 呼叫端（`connectors/providers/controlled.py:182,217`、`connectors/mocks/operations.py:124,139`、`connectors/mocks/ota_delayed_publication.py:265`、`connectors/voice_gateway/boundary.py:1942,1998,2080,2105`）：僅 `ControlledProviderAdapter` 需要將派送前佔位符 `correlation:<business_key>` 升級為供應商權威 `external_reference`。
  - 檢查進行中任務與開啟中 PR：無其他任務或 PR 寫入 `connectors/idempotency.py` 或 `connectors/providers/controlled.py`（既有解阻 PR `#325`、`#328`、`#329`、`#334`、`#337` 皆為純文件 `planning_decision`）。

## 最小範圍修復

本卡為 `mutates_canonical: true` 之 `manual_unblock` 任務，在獨立分支 `antigravity/fv1-interaction-design-dev-2-unblock-manual-unblock`（base `13ddc093a2ac2abb2fcf60b935d97b6ca831f53b`）實施最小契約修復，不改動 `connectors/voice_gateway/boundary.py`、PR #320 或其兩份設計文件：

1. [connectors/idempotency.py](../../../connectors/idempotency.py)：為 `IdempotencyStore.update_result` 新增 keyword-only 參數 `update_external_reference: bool = False`。預設保留 `record.external_reference` 與 `created_count` 不變（恢復 `#293` 之前預設行為）；僅當呼叫端明確傳入 `update_external_reference=True` 且 `result.external_reference` 為非空白字串時才更新 `record.external_reference`。
2. [connectors/providers/controlled.py](../../../connectors/providers/controlled.py)：在 `ControlledProviderAdapter.dispatch` 與 `ControlledProviderAdapter.reconcile` 兩處 `self._ledger.update_result(...)` 顯式傳入 `update_external_reference=True`，保留供應商權威識別升級語意。
3. [tests/full_v1/connectors/test_controlled_provider_adapter.py](../../../tests/full_v1/connectors/test_controlled_provider_adapter.py)：新增 `test_idempotency_update_result_preserves_external_reference_by_default_and_updates_when_opted_in`，驗證預設保留 `external_reference`、opt-in 更新、以及 `Unknown(..., external_reference=None)` 不覆寫既有參考。

## 驗收與證據表（AI_COLLABORATION_GUIDE §0.7）

執行環境：`Python 3.12.3`（`/usr/bin/python3` 與 `/tmp/fvenv/bin/python`）、`pytest 9.2.0`、`Node v24.22.3`。

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| 診斷依賴就緒父卡仍阻塞之原因（Acceptance 1） | `origin/dev` `13ddc093` 含 `#293`（`1dbf643`）；`connectors/idempotency.py` `IdempotencyStore.update_result`、`connectors/voice_gateway/boundary.py:1667-1671,1844,1942,1998,2080,2105` | PR #320 `validate` job `156533042135` 失敗（`24 failed, 3511 passed`）；本機 `13ddc093` 基線重現 `tests/full_v1/voice/gateway_contract`：`24 failed, 32 passed`（pytest）與 `FAILED (failures=1, errors=23)`（unittest），皆為 `RECEIPT_MISSING` | `gh pr view 320`、`gh run view 50727326669 --log-failed`、`/tmp/fvenv/bin/python -m pytest -p no:cacheprovider -q tests/full_v1/voice/gateway_contract`（exit 1）、`python3 -B -m unittest discover -s tests/full_v1/voice/gateway_contract`（exit 1） | 未對 PR #320 的兩份 docs 內容進行改寫 |
| `#293` 回歸修復與最小範圍變更（Acceptance 2） | `connectors/idempotency.py`（`update_external_reference: bool = False`）、`connectors/providers/controlled.py`（`dispatch` / `reconcile` 傳 `update_external_reference=True`）、`tests/full_v1/connectors/test_controlled_provider_adapter.py`（新增 1 筆回歸測試） | 舊版 `13ddc093`：`voice/gateway_contract` `24 failed, 32 passed`（exit 1）→ 修正版：`voice/gateway_contract` + `test_controlled_provider_adapter.py` `83 passed, 155 subtests passed`（exit 0）；unittest `56 tests OK`（exit 0）；完整 `tests --ignore=tests/db` `3536 passed, 1392 warnings, 885 subtests passed`（exit 0） | `/tmp/fvenv/bin/python -B -m pytest -p no:cacheprovider -q tests/full_v1/voice/gateway_contract tests/full_v1/connectors/test_controlled_provider_adapter.py`（exit 0）；`python3 -B -m unittest discover -s tests/full_v1/voice/gateway_contract`（exit 0）；`/tmp/fvenv/bin/python -B -m pytest -p no:cacheprovider tests --ignore=tests/db -q`（exit 0） | 註：初版新測試以 `Succeeded("   ", ...)` 觸發 `connectors/types.py:158` `ValueError`（exit 1），已改為真實合法型別 `Unknown(..., external_reference=None)` 後通過。本 VM 無 PG16／Docker，`db-migration-lifecycle` 與 `db-repository-tests` 待 hosted CI；未測真實供應商、實機或部署 |
| 同層靜態與前端／清冊驗證（配合 `.github/workflows/*.yml` `validate`） | 全倉原檔、文件連結、原型、清冊、秘鑰衛生、工作台前端回歸 | 全數通過（無修改前端／清冊，屬完整回歸確認） | `python3 -B scripts/validate_repository.py`（exit 0，12 原檔 / 1084 連結 / 5 JS）；`node tests/prototype-regression.cjs`（exit 0，18/18）；`python3 -B scripts/full_v1_inventory.py`（exit 0）；`python3 -B -m unittest discover -s tests/full_v1/inventory -v`（exit 0，11/11）；`python3 -B scripts/eng09_preflight.py --env-file .env.example --example`（exit 0）；`python3 -B scripts/check_secret_hygiene.py`（exit 0）；`node tests/workbench_frontend_test.cjs`（exit 0，11/11） | 本 VM 未啟動開發伺服器、瀏覽器 E2E 或 Docker Compose（依 VM 限制） |
| Task-scoped commit/push/PR 證據（Acceptance 3） | 僅變更 `connectors/idempotency.py`、`connectors/providers/controlled.py`、`tests/full_v1/connectors/test_controlled_provider_adapter.py` 與本檔 | 尚未修改 `connectors/voice_gateway/` 或 PR #320 | 提交、普通 non-force push 與 PR URL 由本卡 `handoff` 欄位與 GitHub PR 紀錄，並核對本機 HEAD == 遠端分支 == PR `headRefOid` | Hosted `validate`、`db-migration-lifecycle`、`db-repository-tests` 待 PR 建立／handoff 後由 GitHub Actions 產生 |
| 更新父卡具體解阻下一步（Acceptance 4） | 本檔 `## PARENT_NEXT`；依 orchestrator `apply_unblock_parent_resolution` 契約於本卡合併時寫回父卡 `status` / `next` | 受限於跨任務 worker fence，本 worker 不直接寫入父卡 `ai-status.json` | 合併本解阻 PR 後，由 `transition_after_merge -> apply_unblock_parent_resolution` 將父卡自 `blocked` 恢復為 `todo` 並帶入具體下一步 | 若 PR #320 需保留純 docs 鎖定候選或合併最新 `dev`，見下方 `PARENT_NEXT` |

## PARENT_NEXT

本解阻 PR 合入 `dev` 後，請 `Codex2` 接續 `FV1-INTERACTION-DESIGN-DEV-2`（[PR #320](https://github.com/ajoe734/travel-ai-platform/pull/320)）：

1. 注意 `62a3f4519a32b649f8529a39dffef5d2da983187` 分支基線 `aca58897` 已含 `#293`，因此其 `push` 事件 CI（run `50727318399`）測試的是不含本修復的 `62a3f451` 樹本身，即使 `dev` 已修復仍維持紅燈；只有 `pull_request` 事件的 merge-commit 重跑才會合入修復後的 `dev`。
2. 優先確認 GitHub bus 是否接受 PR #320 在 `62a3f451` 上重跑後轉綠的 `pull_request` CI。若 lifecycle 要求 `push` 與 `pull_request` 皆綠燈，請在 `codex2/fv1-interaction-design-dev-2` 執行普通 `git fetch origin && git merge origin/dev`（禁止 rebase／amend／force-push），確認與 `origin/dev` 差異仍僅兩份 docs（`docs/ux/unified-conversation/application-review.md`、`docs/ux/unified-conversation/interaction-evidence.md`），重跑適用的 `test_client.py`、Node 與 `validate_repository.py`，普通 push 至 PR #320，再以新 `CANDIDATE_SHA` 交 `Codex` 同版獨審與等待三項 CI 轉綠。
3. 保留原卡 `FV1-INTERACTION-DESIGN` 之 Google 設計、實機、完整 Timeline 及外部驗收為待驗。
