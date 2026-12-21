# FV1-ACCEPT-CROSS-DEV-2 的 CI 阻塞決策

2026-12-21，`FV1-ACCEPT-CROSS-DEV-2-UNBLOCK-PLANNING-DECISION`，`Antigravity` 提案，`Codex` 審查。基線 `origin/dev` 為 `13ddc093a2ac2abb2fcf60b935d97b6ca831f53b`。

## 決策與範圍切分

父任務 `FV1-ACCEPT-CROSS-DEV-2`（[PR #317](https://github.com/ajoe734/travel-ai-platform/pull/317)，候選 `299411a056539b7ade156d32550c6a8a8cd23189`，分支 `codex2/fv1-accept-cross-dev-2`，基線 `558808041457e301c2a23748c1a8cfc4164f5c04`，owner `Codex2`，reviewer `Antigravity`）**沒有待裁決的產品或契約問題**。

依據 [full-v1-traceability.json](../../../docs/verification/full-v1-traceability.json) 的 `UCV-AT-010`、`#292`、`#300` 與 `#307`，父卡僅異動唯一 `write_scope`：

- `tests/full_v1/acceptance/test_cross_channel_knowledge.py`（相對 `origin/dev` 僅 +209 行）

該測試以正式 `services/conversations/knowledge.py:search`、`connectors/ragflow:ServerRetrievalScope`、`RagflowRetrievalConnector.retrieve` 及引用投影驗證合成 LINE／VOICE 查詢、跨租戶 chunk 排除、查詢期間撤權、超時不重送第二次檢索與即時交易查詢改走正式交易來源；僅隔離 RAGFlow HTTP transport 與合成測試資料。該候選已獲 `Antigravity` 同 SHA 核准，且 hosted `db-migration-lifecycle` 與 `db-repository-tests`（runs `50724340095` 與 `50724333974`）皆 `SUCCESS`。

明確範圍切分（scope cut）：

1. **不擴充父任務 `write_scopes`**：不將 `connectors/idempotency.py`、`connectors/providers/controlled.py`、`connectors/voice_gateway/` 或 `tests/full_v1/voice/gateway_contract/` 加入 `FV1-ACCEPT-CROSS-DEV-2`，也不改寫已鎖定候選 `299411a056539b7ade156d32550c6a8a8cd23189`。
2. **不重複提交共用修復**：共用修復已由單一寫入者 [PR #346](https://github.com/ajoe734/travel-ai-platform/pull/346)（`FV1-INTERACTION-DESIGN-DEV-2-UNBLOCK-MANUAL-UNBLOCK`，分支 `antigravity/fv1-interaction-design-dev-2-unblock-manual-unblock`，head `8ec4b9b241356e283968a407439189cfbf80faff`，owner `Codex2`，reviewer `Codex`，目前 `OPEN`／`review`）承接。本規劃解阻卡僅記錄決策、證據與接續路徑，不碰觸任何產品程式碼。
3. **保留原卡與下游邊界**：`FV1-ACCEPT-CROSS-DEV-2` 為離線合成驗收，禁止將合成結果列為真實 RAGFlow 實測。合併後由 `FV1-ACCEPT-CROSS` 接回原 60＋12 證據矩陣（保留 `external_pending`）並供 `RAG-VOICE-TOOL-01` 共用；真實 RAGFlow、即時通道、PG 與部署驗收維持獨立待驗。
4. **同源阻塞統一分流**：姊妹解阻單 [PR #325](https://github.com/ajoe734/travel-ai-platform/pull/325)、[PR #328](https://github.com/ajoe734/travel-ai-platform/pull/328)、[PR #329](https://github.com/ajoe734/travel-ai-platform/pull/329)、[PR #334](https://github.com/ajoe734/travel-ai-platform/pull/334)、[PR #337](https://github.com/ajoe734/travel-ai-platform/pull/337)、[PR #348](https://github.com/ajoe734/travel-ai-platform/pull/348) 與 [PR #350](https://github.com/ajoe734/travel-ai-platform/pull/350) 皆源自 `#293`（`1dbf643a28e55589a0f5045e8d89895780e98595`）的語音冪等收據回歸，統一待 PR #346 合入 `dev` 後解除。

## 根因與修復邊界摘要

- **回歸來源**：`#293`（`1dbf643a28e55589a0f5045e8d89895780e98595`）修改 `connectors/idempotency.py` 的 `IdempotencyStore.update_result`，無條件以 `result.external_reference` 覆寫 `record.external_reference`。
- **失敗路徑**：重用同一 `business_operation_key` 時，`connectors/voice_gateway/boundary.py:1667-1671` 以 `existing.external_reference` 查詢 `_dispatch_receipts` 失敗，拋出 `OperationConflictError("RECEIPT_MISSING", "cached receipt missing for reused operation")`，導致 `tests/full_v1/voice/gateway_contract/` 24 個測試失敗。
- **PR #346 修復邊界**：在 `connectors/idempotency.py` 新增預設 `update_external_reference: bool = False`，預設保留原 `external_reference`；僅在 `connectors/providers/controlled.py` 的 `ControlledProviderAdapter` 明確傳入 `update_external_reference=True`，並補測 `tests/full_v1/connectors/test_controlled_provider_adapter.py`。
- **祖先關係（關鍵）**：`299411a056539b7ade156d32550c6a8a8cd23189` 已包含 `#293`（`1dbf643a28e55589a0f5045e8d89895780e98595`）。因此 PR #317 的 `push` workflow（run `50724333974`）測的是不含修復的原樹，即使 PR #346 合入 `dev` 後仍會維持紅燈；只有針對修復後 `dev` 重新產生的 `pull_request` merge-commit CI（或將修復後的 `origin/dev` 正常併入 PR #317）才會納入修復。

## 驗收與證據對照

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| 決策缺口核對與範圍切分（Acceptance 1、2） | [full-v1-traceability.json](../../../docs/verification/full-v1-traceability.json) `UCV-AT-010`；PR #317 唯一差異檔 `tests/full_v1/acceptance/test_cross_channel_knowledge.py`（+209 行）；單一修復 PR #346（`8ec4b9b2`） | 無待裁決產品／契約選項；PR #317 基線 `55880804` 已含 `#293`（`1dbf643`）；`Antigravity` 同 SHA 核准已存在 | `git diff --stat origin/dev...299411a`（exit 0，僅 1 檔 +209）、`git merge-base --is-ancestor 1dbf643 299411a`（exit 0）、`gh pr view 317`／`gh pr view 346`（exit 0，PR #346 `OPEN`，`mergeCommit: null`） | 不得以合成測試宣稱真實 RAGFlow 驗收完成；PR #346 尚未合入 `dev` |
| 父卡 CI 阻塞定位與 `#346` 合成組合重現 | `connectors/idempotency.py:IdempotencyStore.update_result`、`connectors/voice_gateway/boundary.py:1667-1671`、`connectors/providers/controlled.py` | Round 1（`299411a` 原樹）：知識／UCV-AT-010 全綠（33 passed、323 subtests），voice contract 24 failed／32 passed（`RECEIPT_MISSING`）→ Round 2（疊加 `#346` 三檔 `8ec4b9b`）：116 passed、6 warnings、478 subtests passed | Python 3.12.3 `/tmp/fvenv/bin/python`；PR #317 hosted `validate`：[50724340095/156523581582](https://github.com/ajoe734/travel-ai-platform/actions/runs/50724340095/job/156523581582)（24 failed, 3465 passed, exit 1）、[50724333974/156523563375](https://github.com/ajoe734/travel-ai-platform/actions/runs/50724333974/job/156523563375)（24 failed, 3456 passed, exit 1）；本機隔離重現 exit 0／exit 1 → exit 0 | 隔離暫存疊加測試僅證明修復相容性，**不取代** PR #317 的 hosted CI；本機未跑 PG、瀏覽器或真實供應商 |
| 本卡 canonical 文件交付與靜態驗證（Acceptance 3） | 本檔 `support/unblock/FV1-ACCEPT-CROSS-DEV-2/FV1-ACCEPT-CROSS-DEV-2-UNBLOCK-PLANNING-DECISION.md`（無產品碼差異） | 文件變更，不適用產品前後重現 | `python3 scripts/validate_repository.py` 與 `git diff --check` 退出 0；完整 `CANDIDATE_SHA`、遠端分支與 PR 連結見本卡 `handoff` | 本純文件 PR 若在 `#346` 合入 `dev` 前跑 hosted `validate`，仍可能受同源 24 個 voice 測試影響而紅燈 |
| 父卡更新與交接邊界（Acceptance 4） | 本檔 `## PARENT_NEXT`；依 orchestrator `apply_unblock_parent_resolution` 契約於合併時回寫父卡 | 受限於跨卡 worker fence，本 worker 不直接寫入父卡 `ai-status.json` 或修改 PR #317 分支 | 本機 `ai-status.sh` 僅更新本卡狀態並於 `handoff` 附 `PARENT_STATUS`／`PARENT_NEXT` 指引 | 由 Supervisor 在合併流程依 `#346` 實際合入狀態套用 `PARENT_STATUS` 與 `PARENT_NEXT` |

## 可重跑的合成比對

使用隔離暫存目錄與 `git archive`，不修改任何候選分支或工作樹（Python 3.12.3，`/tmp/fvenv/bin/python`）：

```bash
d=$(mktemp -d)
trap 'rm -rf "$d"' EXIT
git archive 299411a056539b7ade156d32550c6a8a8cd23189 | tar -x -C "$d"
# Round 1a（預期 exit 0：33 passed, 4 warnings, 323 subtests passed）
(cd "$d" && /tmp/fvenv/bin/python -B -m pytest -p no:cacheprovider -q \
  tests/full_v1/acceptance/test_cross_channel_knowledge.py \
  tests/full_v1/test_conversation_knowledge.py \
  tests/full_v1/source_context/test_ragflow_retrieval.py)
# Round 1b（預期 exit 1：24 failed, 32 passed, 2 warnings, 107 subtests passed）
(cd "$d" && /tmp/fvenv/bin/python -B -m pytest -p no:cacheprovider -q \
  tests/full_v1/voice/gateway_contract)
# 疊加 PR #346（8ec4b9b）修復檔案
git archive 8ec4b9b241356e283968a407439189cfbf80faff \
  connectors/idempotency.py \
  connectors/providers/controlled.py \
  tests/full_v1/connectors/test_controlled_provider_adapter.py | tar -x -C "$d"
# Round 2（預期 exit 0：116 passed, 6 warnings, 478 subtests passed）
(cd "$d" && /tmp/fvenv/bin/python -B -m pytest -p no:cacheprovider -q \
  tests/full_v1/acceptance/test_cross_channel_knowledge.py \
  tests/full_v1/test_conversation_knowledge.py \
  tests/full_v1/source_context/test_ragflow_retrieval.py \
  tests/full_v1/voice/gateway_contract \
  tests/full_v1/connectors/test_controlled_provider_adapter.py)
```

## PARENT_NEXT

若 [PR #346](https://github.com/ajoe734/travel-ai-platform/pull/346)（或等效 `#293` 修復）尚未合入 `dev` 且轉綠，Supervisor 合併本純文件決策時**請保持父卡 `PARENT_STATUS=blocked`、`waiting_for=Codex2`**，不可因本文件合併就提前解除阻塞。

待 PR #346（或等效修復）合入 `dev` 且 `dev` CI 轉綠後，請依既有流程恢復 `FV1-ACCEPT-CROSS-DEV-2`（PR #317），採以下任一路徑：

1. **路徑 A（保留鎖定候選 `299411a056539b7ade156d32550c6a8a8cd23189`）**：確認 GitHub bus／lifecycle 是否接受針對含修復最新 `dev` 重新產生的 `pull_request` merge-commit CI 綠燈（註：`push` run `50724333974` 固定測不含修復的原樹 `299411a`，重跑仍會紅燈）。若接受，保留 `299411a` 與既有 `Antigravity` 同 SHA 核准，待 `validate`、`db-migration-lifecycle`、`db-repository-tests` 皆綠後由 lifecycle 合併並另記 merge SHA。
2. **路徑 B（需 push 與 PR 皆綠或必須推進 head）**：依 candidate lifecycle 解除候選鎖定，由原 owner `Codex2` 在 `codex2/fv1-accept-cross-dev-2` 執行普通 `git fetch origin && git merge origin/dev`（禁止 rebase／amend／force-push），確認相對 `origin/dev` 差異仍僅 `tests/full_v1/acceptance/test_cross_channel_knowledge.py`，重跑上述三份 knowledge/UCV-AT-010 pytest、`python3 scripts/validate_repository.py` 與 `git diff --check origin/dev...HEAD`，普通推送至 PR #317，以新 `CANDIDATE_SHA` 交 `Antigravity` 重做同版獨審並等待三項 hosted CI 轉綠。

合併後由 `FV1-ACCEPT-CROSS` 接回原 60＋12 證據矩陣並供 `RAG-VOICE-TOOL-01` 共用；禁止將合成結果列為真實 RAGFlow 實測。

## 2026-12-21 續辦：#346 已合入後的決議增量

本段續接原作者 `Antigravity` 的候選
`da9e7f94cb36512b15d10ed64b4231dbb74d2d30`（PR #352），不改寫其
`Codex` 同 SHA 審查或失敗記錄；本卡新的候選僅攜帶這份原決議文件與本段增量。

### 已結案的規劃問題

PR #346 已於 2026-12-21 合入 `dev`，merge commit 為
`e6bb498621d2ebe87a4a95e8faa2c897306bafa0`。因此原先「#317 的非本卡
語音收據回歸由誰修」不是待選的產品／契約決策：修正已由指定單一寫入者的
`IdempotencyStore.update_result(..., update_external_reference=False)` 預設保留
語音 receipt binding，且只有 `ControlledProviderAdapter` 明確 opt-in 更新
provider reference。父卡的唯一差異仍是
`tests/full_v1/acceptance/test_cross_channel_knowledge.py`（相對最新 `origin/dev`
仍為一檔 +209 行）。

原 #352 的 hosted 結果也已完整讀取並保留，而不是以 #346 的合併覆蓋它：

| Run | 觸發／候選 | 最終結果 | 判讀 |
| --- | --- | --- | --- |
| `50746009296` | `push`／`da9e7f9` | `validate` failure；`db-migration-lifecycle`、`db-repository-tests` success | 候選樹不含 #346；失敗發生在 ENG-09 unit regression 的既有語音 receipt 回歸。 |
| `50746036442` | `pull_request`／`da9e7f9` | `validate` failure；`db-migration-lifecycle`、`db-repository-tests` success | 同一舊樹與同一原因；不可當成 #346 後的 CI 結果。 |
| PR #346 checks | 修復候選 | `validate`、`db-migration-lifecycle`、`db-repository-tests` 均 success | 證明修復 PR 自身的 hosted CI 已綠；不取代 #317 新候選的 CI。 |

### 父卡仍保持 blocked：具體接續而非直接解除

本解阻卡只消除了「缺少產品／契約決策」這一項。`FV1-ACCEPT-CROSS-DEV-2`
目前仍須保持 `blocked`、`waiting_for=Codex2`：它的 `299411a` 已鎖定且兩個舊
`validate` run 均為紅燈，不能藉由本文件或本機合成測試替代正式 lifecycle。

下一個可執行單元由原 owner `Codex2` 在父卡 worktree 進行，且必須先經原生
`resume-blocked`／寫入租約流程：

1. `git fetch origin`，在已發布的 `codex2/fv1-accept-cross-dev-2` 使用普通
   `git merge origin/dev`；不得 rebase、amend 或 force-push。
2. 確認相對新 `origin/dev` 的差異仍僅該 UCV-AT-010 acceptance test，執行
   knowledge/UCV-AT-010 三檔 pytest、`tests/full_v1/voice/gateway_contract`、
   `tests/full_v1/connectors/test_controlled_provider_adapter.py`、
   `python3 -B scripts/validate_repository.py` 和 `git diff --check origin/dev...HEAD`。
3. 普通 push 產生新的 #317 candidate；由 `Antigravity` 對新 SHA 重做獨立審查，
   再等待該 SHA 的 `validate`、`db-migration-lifecycle` 與
   `db-repository-tests` hosted CI。新 SHA 合併後才可恢復原 60＋12 證據矩陣；
   `UCV-AT-010` 的離線 RAGFlow transport mock 仍不等同真實 RAGFlow 驗收。

### 本輪證據表（AI Collaboration Guide §0.7）

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| 舊 #352 CI 失敗的結論與 #346 修復邊界 | 本檔本段；`e6bb498` 的 `connectors/idempotency.py`、`connectors/providers/controlled.py`、`tests/full_v1/connectors/test_controlled_provider_adapter.py` | `da9e7f9` 的 `50746009296`／`50746036442` 皆 validate failure；`origin/dev` 含 `e6bb498` 後 gateway contract + controlled adapter 83 passed／155 subtests | `gh run view 50746009296`、`gh run view 50746036442`、`/tmp/fvenv/bin/python -B -m pytest -p no:cacheprovider -q tests/full_v1/voice/gateway_contract tests/full_v1/connectors/test_controlled_provider_adapter.py`；exit 0，Python 3.12.3 | 本機 mock／單元回歸不取代 #317 的新 hosted CI、PG、browser 或真實 RAGFlow。 |
| canonical 規劃決議與 scope cut | 本檔；`git diff --stat origin/dev...origin/codex2/fv1-accept-cross-dev-2` | 父卡相對修復後 dev 仍只改一檔 +209；不擴充 write scope，且不改寫已發布候選 | `git diff --stat`、`git diff --check origin/dev...origin/codex2/fv1-accept-cross-dev-2`；exit 0 | 父卡必須產生新 SHA、重審與三項 hosted CI；本卡不直接解除 blocked。 |
| 本卡文件候選靜態核對 | 本檔（純文件） | 不適用產品前後重現 | `python3 -B scripts/validate_repository.py`；exit 0（12 original files、1089 links、5 JS scripts）；`git diff --check origin/dev...HEAD`；exit 0 | 新候選的 hosted CI 由 handoff 後收錄；不宣稱已通過。 |
