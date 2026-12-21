# FV1-CHANNELS-TEXT-DEV-3 解阻紀錄

2026-12-21 核對。父卡 [#315](https://github.com/ajoe734/travel-ai-platform/pull/315) 的已審候選、遠端分支及 PR head 均為 `ddfec9c9a9962607ba012de469958231304e0e30`。相對 dev `13ddc093a2ac2abb2fcf60b935d97b6ca831f53b`，只改了文字入口、文字映射契約與兩個文字測試。兩個入口均將服務端 now 送入 _validate_lease。無須改寫文字候選或重複提交 [#346](https://github.com/ajoe734/travel-ai-platform/pull/346) 的修正。

| 驗收項 | 依據、結果及限制 |
|---|---|
| 定位父卡阻塞 | [push](https://github.com/ajoe734/travel-ai-platform/actions/runs/50731080440/job/156544879699) 和 [PR](https://github.com/ajoe734/travel-ai-platform/actions/runs/50731087520/job/156544903069) 的 validate 均為 24 failed、3516 passed，四個 DB jobs 成功。下方重現的 24 個失敗均在 voice/gateway_contract。 |
| 修正邊界 | connectors/idempotency.py 的 IdempotencyStore.update_result 用供應商參照覆蓋 execution_ref。重用同一 business operation key 時，connectors/voice_gateway/boundary.py:1667–1671 以 existing.external_reference 查不到原收據，拋出 RECEIPT_MISSING。#346 讓預設更新保留原參照，僅由 ControlledProviderAdapter 明確選擇更新。合成組合驗證通過，未改產品碼。 |
| 交付證據 | 本卡僅新增此文件。以 Task-ID trailer、遠端分支與 handoff 的 CANDIDATE_SHA、PR_URL 對照同一版。文件不適用產品修正前後比較。 |
| 父卡接續 | 見下方 PARENT_NEXT。派工工具只允許本卡寫入，父卡由 Supervisor 在合併流程套用。尚未驗證合併後 CI、實際渠道或部署，本機未跑 PG。 |

## 可重跑的合成比對

以 /tmp/fvenv/bin/python 執行。第一輪 exit 1，24 failed、69 passed。第二輪 exit 0，120 passed，含新增的 provider 測試範圍。兩輪各有 6 warnings。暫存目錄沒有修改任一候選。

```bash
d=$(mktemp -d)
git archive ddfec9c9a9962607ba012de469958231304e0e30 | tar -x -C "$d"
(cd "$d" && /tmp/fvenv/bin/python -B -m pytest -p no:cacheprovider -q tests/full_v1/voice/gateway_contract tests/full_v1/conversations/test_text*.py)
git archive 8ec4b9b241356e283968a407439189cfbf80faff connectors/idempotency.py connectors/providers/controlled.py tests/full_v1/connectors/test_controlled_provider_adapter.py | tar -x -C "$d"
(cd "$d" && /tmp/fvenv/bin/python -B -m pytest -p no:cacheprovider -q tests/full_v1/voice/gateway_contract tests/full_v1/conversations/test_text*.py tests/full_v1/connectors/test_controlled_provider_adapter.py)
```

## PARENT_NEXT

Supervisor 請先確認 #346 或等效修正已合入 dev 且 CI 成功。此前保持父卡 blocked。之後由 Codex2 保留 #315 已審 head，透過既有流程取得包含新基線的 PR 檢查，核對實測版本及必要 jobs。重跑舊 push 仍只會測原樹。若必須更新分支，先依流程解除候選鎖定，再由原 owner 合併 origin/dev、普通推送並對新 SHA 重新獨審及 CI。不得以暫存組合測試代替父卡 CI。
