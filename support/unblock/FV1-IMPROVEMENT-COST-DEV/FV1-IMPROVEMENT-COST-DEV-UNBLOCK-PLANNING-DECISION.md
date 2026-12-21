# FV1-IMPROVEMENT-COST-DEV 的 CI 阻塞決策

2026-12-21，FV1-IMPROVEMENT-COST-DEV-UNBLOCK-PLANNING-DECISION，Codex 提案，Codex2 審查。

## 父任務保持 blocked，等待 #295 在修復後的合併樹獨立驗證

[PR #295](https://github.com/ajoe734/travel-ai-platform/pull/295) 的 Antigravity 候選
`da0dd8a751f6fa653f80f25bb3d7338512cce1e9` 已由 Codex 同版核准。維持該候選及
[成本規格](https://github.com/ajoe734/travel-ai-platform/blob/da0dd8a751f6fa653f80f25bb3d7338512cce1e9/specs/full_v1/improvement/non_order_costs.md)。
`read_improvement_order_rows`、`build_store_sources`、`calculate_periods` 仍按租戶、期間與幣別納入未成交成本。
原 PG 案例的已知成本為 100 + 50，貢獻為 850，訂單分母維持 1。保留來源去重、缺失與人工補救排除規則，無待裁決的成本口徑。

1. 共用修復已由 [#346](https://github.com/ajoe734/travel-ai-platform/pull/346) 合入 dev，無須重派。父卡七個 write_scopes 均未涵蓋 connectors。FV1-VOICE-GATEWAY-DEV-2 的收據投影範圍也未授權修改 connector。本決策只交付定位與分流。
2. 修復合入 dev 後，請由 Supervisor／GitHub bus 讓 #295 對**含修復的最新基底**重新產生 PR 合併測試，核對 head 仍為上述 SHA。重跑舊合併快照無法驗證新基底。等 validate、db-repository-tests、db-migration-lifecycle 都通過且機器紀錄同版 CI 成功，再由 Chair 依 `candidate_ci_recovered` 恢復整合，另記 merge SHA。若必須改 head，由原 owner 依流程重開、合併 dev、普通推送並重新獨審與 CI。本文件合併本身不證明父卡已恢復。

## 原候選的共用回歸與修復邊界

[語音契約](../../../docs/sd/voice-gateway-boundary.md) 要求先核對收據與授權，再比較請求內容。
`connectors/voice_gateway/boundary.py` 的 `_handle_tool_proposal` 以 execution_ref 登記
`record_dispatch` 與 `_reserve_dispatch_receipt`。四處 `update_result` 可經
`_to_operation_result` 帶入另一個 operation_ref。#293 的
`connectors/idempotency.py:IdempotencyStore.update_result` 會把非空回傳值寫回
`record.external_reference`。重播用此欄查原收據，於 boundary.py:1667–1671 提早拋出
`RECEIPT_MISSING`，連合法重播及同權限異內容的 `BUSINESS_KEY_CONFLICT` 都受影響。

修復須讓語音派送索引保留原 execution_ref，結果與別名仍可查核。可在共用更新介面明示保留原索引並覆蓋語音全部更新入口。
`connectors/providers/controlled.py` 的 lookup 使用更新後的 external_reference，須保留其行為，並核對
`connectors/mocks/{operations,ota_delayed_publication}.py`。不可全域回退、改 business key、略過歸屬核對或缺收據就重派。
驗收需涵蓋成功與 UNKNOWN 重播不重派、異內容衝突、跨租戶／目錄／會話拒絕、真缺收據仍拒絕，以及供應商查核與快照還原回歸。

## 驗收與重現

| 驗收項 | 依據與結果 | 證據與限制 |
| --- | --- | --- |
| 成本範圍與阻塞分流 | #295 的七檔差異限於改善指標。push 三項通過，PR 的兩項 DB 通過，validate 失敗 | [push](https://github.com/ajoe734/travel-ai-platform/actions/runs/50726930851)、[PR validate](https://github.com/ajoe734/travel-ai-platform/actions/runs/50726937871/job/156531815849)、[PR DB](https://github.com/ajoe734/travel-ai-platform/actions/runs/50726937871/job/156531815491)。此為原合併樹結果 |
| 定位與修復邊界 | Python 3.12.3，以下依序為 56 通過 exit 0、1 failure + 23 errors exit 1、同樣 24 項失敗 exit 1。最後只換舊帳本，56 通過 exit 0 | 代表案例為 test_dual_catalog_isolation.py:421。隔離比對只定位回歸，未交付產品修正 |
| 文件、交接與下一步 | 本檔記錄決策，本 worker 對父卡執行 ai-status.sh note 被拒（Dispatched worker cannot mutate a different task）。請 Supervisor 將上述下一步寫入父卡，保留 blocked 與候選，並在 helper 結案時核對父卡狀態。版本、PR 與檢查結果以本卡 handoff 為準 | 文件改動無產品新舊版可比較。本機未跑 PG、瀏覽器、實際供應商或部署 |

在含下列 Git 物件的工作樹執行。各版使用獨立暫存目錄，最後一步只修改匯出副本。

```bash
d=$(mktemp -d)
for rev in 427bb8d 1dbf643 13ddc09; do
  mkdir "$d/$rev"
  git archive "$rev" connectors tests/full_v1/voice/gateway_contract specs docs/sd | tar -xf - -C "$d/$rev"
  (cd "$d/$rev" && python3 -m unittest discover -s tests/full_v1/voice/gateway_contract)
  echo "$rev exit=$?"
done
git show 427bb8d:connectors/idempotency.py > "$d/13ddc09/connectors/idempotency.py"
(cd "$d/13ddc09" && python3 -m unittest discover -s tests/full_v1/voice/gateway_contract)
```

## #325 同步 #346 後的複驗（2026-12-21）

Codex2 已審的 `500af7ba86d1e47c8b7965ad0d38831ff24c3dae` 在
[PR validate](https://github.com/ajoe734/travel-ai-platform/actions/runs/50731790036/job/156547169281)
仍有 24 項失敗（exit 1）。合併 dev `e6bb498621d2ebe87a4a95e8faa2c897306bafa0`
後，`IdempotencyStore.update_result` 預設保留索引，語音四個入口沿用預設。
`ControlledProviderAdapter` 派送及查核兩處明示 `update_external_reference=True`。

| 驗收項 | 同步版 4cb8eacba3c4cebc050b38ac8e34d02cc8b38ff2 的結果 |
| --- | --- |
| 語音重播、拒絕與供應商查核 | Python 3.12.3，`python3 -m unittest discover -s tests/full_v1/voice/gateway_contract` 56 通過。系統 Python 缺 pytest，改用虛擬環境執行 `python -m pytest -q tests/full_v1/connectors tests/full_v1/voice/gateway_contract` 共 112 通過，含上述語音案例。兩次成功命令均 exit 0，供應商為模擬 |
| 文件與決議 | `python3 scripts/validate_repository.py`、`git diff --check origin/dev...HEAD` 均 exit 0。相對 dev 只新增本檔。母卡仍為 blocked，等待 Codex2，原 #295 SHA 不變 |
| 整合條件 | 最終文件版的完整 SHA 與 hosted 結果見 [#325](https://github.com/ajoe734/travel-ai-platform/pull/325) 及本卡交接。合併後 Supervisor 須核對母卡仍按上方第 2 步獨立驗證，禁止以 #325 的 CI 解鎖 #295 |
