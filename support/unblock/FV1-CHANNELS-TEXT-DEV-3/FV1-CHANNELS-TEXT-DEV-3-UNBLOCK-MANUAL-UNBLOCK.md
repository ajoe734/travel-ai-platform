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

## #346 合入後的基線比對

2026-12-21 06:50:42 UTC，[#346](https://github.com/ajoe734/travel-ai-platform/pull/346) 的六項檢查成功後合入 dev `e6bb498621d2ebe87a4a95e8faa2c897306bafa0`。[合入後的 CI](https://github.com/ajoe734/travel-ai-platform/actions/runs/50746224316) 在本次比對時仍排隊。Antigravity 已審的 [#348](https://github.com/ajoe734/travel-ai-platform/pull/348) 舊版 `50c8c316ca2f53ac83944b5e5f150e2729257a91` 的 [push](https://github.com/ajoe734/travel-ai-platform/actions/runs/50744775399) 與 [PR](https://github.com/ajoe734/travel-ai-platform/actions/runs/50744782581) 各有 24 failed、3511 passed。兩個 PR 取回的合併參照都仍以 `13ddc09` 為第一父提交。

以同一組測試比較下列 Git 物件。將上方第一個 git archive 的版本換成表內物件，在各自的新暫存目錄執行上方第二條 pytest 命令。每輪均有 6 warnings。

| PR | 舊合併參照，exit 1 | 含 e6bb498 的版本，exit 0 |
|---|---|---|
| #315 | `cf272771b9ebbb73e5df40dff90acab84868a845`，24 failed、95 passed | `git merge-tree --write-tree e6bb498 ddfec9c` 產生 `dbdc8968c13f98cf9814345e6890adbef9f1f0ae`，120 passed |
| #348 | `9a9eddda67cdf372b95345194a77ddb1480f41b0`，24 failed、90 passed | 本卡經 start 後合併 origin/dev 的 `a8c313aa0f24c052c9233e30dccd20dc9943d3b5`，115 passed |

## PARENT_NEXT

Supervisor 請核對 dev run 50746224316，成功後讓 Codex2 接續 #315。先核對最新 PR 檢查是否包含 e6bb498，舊 push 重跑仍缺修正。若仍是舊基線，由 Codex2 經 start 解除舊交審，在父卡工作樹合併 origin/dev、驗證、普通推送並交 Codex 對新 SHA 獨審及跑 CI。目前保留父卡 blocked。本卡只更新 #348，合成比對不能代替父卡 CI。
