# VOICE-E2E-TRAVEL-01-DEV 解除阻塞決策（2026-12-21）

## 父卡下一步

請 Supervisor 依失敗候選流程恢復 VOICE-E2E-TRAVEL-01-DEV 派工。共用修復 [#346](https://github.com/ajoe734/travel-ai-platform/pull/346) 已合入 dev，無待決產品選項。保留 [#345](https://github.com/ajoe734/travel-ai-platform/pull/345) 歷史，不擴大父卡寫入範圍。

1. Codex 在父卡 worktree 先 fetch，確認 PR head 仍為 Antigravity 已審的 `b767503e837dbe522f21267d5a7626483e9590b2`、validate 已失敗且候選已解除鎖定。若已有新候選，先查其審查與 CI，不覆寫。
2. 確認 origin/dev 含 `e6bb498621d2ebe87a4a95e8faa2c897306bafa0`，以 `git merge origin/dev` 同步，重跑下列離線回歸、repository validation 與 secret hygiene。對 dev 的差異只保留 scripts/verify_travel_voice.py 和 tests/voice_evidence_test.py。普通 push 後核對本機、遠端與 PR head，交 Antigravity 重審新 SHA，等同版 CI 與合併。
3. 依 20d55580 的 docs/collaboration/unified-conversation-implementation-tasks.md UCV-11／12，原卡 VOICE-E2E-TRAVEL-01 以實際合併 SHA 執行 `python3 scripts/verify_travel_voice.py MERGE_SHA rows.json`。verify() 的 external_acceptance 維持 external_pending，七類證據與十二情境仍須外部收證。

## 定位與驗證

| 驗收項 | 依據與結果 | 限制 |
| --- | --- | --- |
| 共用失敗 | [父卡 validate](https://github.com/ajoe734/travel-ai-platform/actions/runs/50744465109/job/156586980302) 與 [舊 dev 13ddc09](https://github.com/ajoe734/travel-ai-platform/actions/runs/50727589483/job/156533853864) 的 FAILED 節點各 24 筆，排序去重後 diff 退出 0。test_dual_catalog_isolation.py 的 test_operation_isolation_and_payload_conflict 原得 RECEIPT_MISSING，預期 BUSINESS_KEY_CONFLICT 且僅呼叫一次。 | 舊候選 CI 仍失敗。 |
| 契約歸屬 | connectors/voice_gateway/boundary.py 的 _handle_tool_proposal 以 execution_ref 存收據，重用時按 external_reference 查找。#346 讓 connectors/idempotency.py 的 IdempotencyStore.update_result 預設保留該索引，僅 connectors/providers/controlled.py 明示更新。修復版單跑上述案例 1 passed，24 案加適配器 51 passed、80 subtests passed，均退出 0。 | 不改共用程式、不放寬重播或衝突檢查。 |
| 父卡相容性 | 以下暫存合併樹 321b78e0fb2fd06c6c4f5876e17fd8bb3d069624，401 passed、80 subtests passed，退出 0。包含父卡前次 F1 的 .log／.txt 缺件報告回歸。 | 離線合成，未執行 DB、瀏覽器、供應商或部署。合併樹不代表已發布候選。 |
| 文件與交接 | 本卡只新增此決策，無產品修正版。python3 scripts/validate_repository.py 與 git diff --cached --check 退出 0。提交、分支與 PR 見本卡 handoff。 | ai-status.sh note 拒絕跨卡寫入，父卡 next 由 Supervisor 依首節更新。 |

在本次 VM 使用既有測試環境重查，於 repository 根目錄執行以下命令。

```bash
set -eo pipefail
nodes=$(gh run view 50744465109 --job 156586980302 --log-failed | grep -oE 'FAILED tests/[^ ]+' | sort -u | cut -d' ' -f2)
test "$(echo "$nodes" | wc -l)" -eq 24
tree=$(git merge-tree --write-tree b767503 e6bb498)
d=$(mktemp -d)
git archive "$tree" scripts tests connectors services specs docs | tar -x -C "$d"
(cd "$d" && PYTHONPATH=/usr/lib/python3/dist-packages /tmp/voice-e2e-travel-01-dev-env/bin/python -m pytest -q tests/voice_evidence_test.py tests/full_v1/acceptance $nodes tests/full_v1/connectors/test_controlled_provider_adapter.py)
```
