# FV1-IMPROVEMENT-COST-DEV 的 CI 阻塞決策

2026-12-21，FV1-IMPROVEMENT-COST-DEV-UNBLOCK-PLANNING-DECISION，Codex 提案，Codex2 審查。

## 決策：共用修復已合入，#295 接續處理成本分組退修

[#346](https://github.com/ajoe734/travel-ai-platform/pull/346) 已以 `e6bb498` 合入 dev。
[#325](https://github.com/ajoe734/travel-ai-platform/pull/325) 只記錄回歸定位與範圍切分。
connector 不在父卡七個授權檔案內，無須重派共用修復，也沒有待裁決的新成本口徑。

1. Antigravity 在 [#295](https://github.com/ajoe734/travel-ai-platform/pull/295) 原分支將含 #346 的 dev `c97893a` 合入舊版 `da0dd8a`，產生 `852bcde`，補上[成本規格與驗證紀錄](https://github.com/ajoe734/travel-ai-platform/blob/07a31d3cb6fd65c6c0013379722117cf28d7e167/specs/full_v1/improvement/non_order_costs.md) 後，於 07:28:07 UTC 交付 `07a31d3cb6fd65c6c0013379722117cf28d7e167` 給 Codex 獨審。
2. 07:29:33 UTC，Codex 將該版退回，父卡轉為 `in_progress`。Antigravity 接續修正收款後重查原期間時，異幣或不同精度的人工補救成本消失的問題。保留訂單單位的 mismatch 與 partial，按耗用自身幣別、精度及 `occurred_at` 單列一次，不換匯，保留來源與補正，該組訂單分母為 0、貢獻為 null。
3. 修正版須由 Codex 重新獨審，且 #295 同一 SHA 的 hosted `validate`、`db-repository-tests`、`db-migration-lifecycle` 全數通過才可合併，另記 merge SHA。父卡後續以 `ai-status.sh show FV1-IMPROVEMENT-COST-DEV` 為準。不得沿用舊版核准、回寫舊狀態或以 #325 的 CI 代替 #295 驗收。

## 原候選的共用回歸與修復邊界

[語音契約](../../../docs/sd/voice-gateway-boundary.md) 要求先核對收據與授權，再比較請求內容。
`connectors/voice_gateway/boundary.py` 的 `_handle_tool_proposal` 以 execution_ref 登記
`record_dispatch` 與 `_reserve_dispatch_receipt`。四處 `update_result` 可經
`_to_operation_result` 帶入另一個 operation_ref。#293 的
`connectors/idempotency.py:IdempotencyStore.update_result` 會把非空回傳值寫回
`record.external_reference`。重播用此欄查原收據，於 boundary.py:1667–1671 提早拋出
`RECEIPT_MISSING`，連合法重播及同權限異內容的 `BUSINESS_KEY_CONFLICT` 都受影響。

修復邊界為保留語音派送索引的原 execution_ref，讓結果與別名仍可查核。實作見下方 #346 複驗。
`connectors/providers/controlled.py` 的 lookup 使用更新後的 external_reference，須保留其行為，並核對
`connectors/mocks/{operations,ota_delayed_publication}.py`。不可全域回退、改 business key、略過歸屬核對或缺收據就重派。
驗收需涵蓋成功與 UNKNOWN 重播不重派、異內容衝突、跨租戶／目錄／會話拒絕、真缺收據仍拒絕，以及供應商查核與快照還原回歸。

## 驗收與重現

| 驗收項 | 依據與結果 | 證據與限制 |
| --- | --- | --- |
| 成本範圍與阻塞分流 | 舊版 #295 `da0dd8a` 的七檔差異限於改善指標。push 三項通過，PR 的兩項 DB 通過，validate 失敗 | [push](https://github.com/ajoe734/travel-ai-platform/actions/runs/50726930851)、[PR validate](https://github.com/ajoe734/travel-ai-platform/actions/runs/50726937871/job/156531815849)、[PR DB](https://github.com/ajoe734/travel-ai-platform/actions/runs/50726937871/job/156531815491)。此為原合併樹結果 |
| 定位與修復邊界 | Python 3.12.3，以下依序為 56 通過 exit 0、1 failure + 23 errors exit 1、同樣 24 項失敗 exit 1。最後只換舊帳本，56 通過 exit 0 | 代表案例為 test_dual_catalog_isolation.py:421。隔離比對只定位回歸，未交付產品修正 |
| Codex2 退回 #325 `30e94bd` | 本檔舊版第 5、37、64 行仍要求等待舊版。上方決策及兩張表已改按父卡 handoff 與 reopen 的時間順序記錄 | `gh pr view 346` 確認已合併，`git merge-base --is-ancestor e6bb498 07a31d3` exit 0。父卡已由 Codex 的 reopen 寫入具體下一步，保留其最新交接 |
| #295 獨審未解項 | 父卡審查紀錄顯示，2/1 人工成本 11（USD/usd-v2 或 TWD/twd-v2）在 2/2 收款 TWD/twd-v1 後重查 2/1，原單位整組消失。見 `sources.py:_build_order_rows`、`improvement_metrics.py:_effective_order_costs` 的 same_unit 篩選與 `_measures` 分組 | 父卡須在 `tests/full_v1/improvement/test_non_order_costs.py` 驗證 order、payment 兩種基準、快照去重、估算與跨期，沿用成本規格補證。本卡未修改或驗收成本程式 |
| #325 文件交付 | Python 3.12.3，`python3 scripts/validate_repository.py`、`git diff --check origin/dev` 均 exit 0。核對本檔相對連結及父卡規格版本 | 本卡 handoff 記錄完整提交、遠端分支與 PR head。純文件修訂，未執行本機 PG、瀏覽器、真實供應商或部署 |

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
| 文件與決議 | `python3 scripts/validate_repository.py`、`git diff --check origin/dev...HEAD` 均 exit 0。相對 dev 只新增本檔。此列僅記錄同步版的靜態檢查 |
