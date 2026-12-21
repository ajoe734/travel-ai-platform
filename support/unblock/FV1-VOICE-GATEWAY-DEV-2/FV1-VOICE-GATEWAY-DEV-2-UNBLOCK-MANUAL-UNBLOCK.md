# FV1-VOICE-GATEWAY-DEV-2 手動解阻定位

## 結論

`21ddacb2ecbdc61dd947be14c4d878a2bf1cf1ed` 曾因共用
`VoiceGatewayBoundary` 的重用收據快取缺陷而無法通過必要 gate。該缺陷存在於父卡
基線 `13ddc093a2ac2abb2fcf60b935d97b6ca831f53b`，不在父卡五個 write scopes 內；
當時不可藉由改寫已審候選或在父卡範圍外塞入修復來解除。

這是 `21ddacb2` 的歷史診斷與接回流程，不是目前 parent 的阻擋或待辦。共用 gateway
修復已接入後繼候選、完成同 SHA 審查與 CI，並已 merge；現行 parent machine truth 為
`done`。本 helper 只保留可重跑的歷史定位，不要求任何人重新阻擋、合併或產生 parent
candidate。

## 2026-12-21 解阻複核

上述結論適用於舊 parent candidate
`21ddacb2ecbdc61dd947be14c4d878a2bf1cf1ed`；它不是目前 parent 的狀態。
共用 gateway 修復已接入 parent branch 的後繼候選
`4d780c02d8f920c8f14c91740d77801b0ee5c61a`（PR #327），並以 merge
`c97893ae05eb906c0d5cef3c445c751b2b13d5a1` 可達。因此 parent 不再因 F1 等待另一個
產品修復；目前 machine truth 已完成 lifecycle，狀態為 `done`，而非 `blocked` 或
仍待 owner-side candidate 工作。

| 複核項目 | 證據（2026-12-21） | 結論／下一步 |
| --- | --- | --- |
| F1 共用 gateway 修復已接回 | parent task 的 candidate 為 `4d780c02...`；其 merge `c97893ae...` 已由 machine truth 記為 reachable | 不要以舊 `21ddacb2` 或本 helper 的舊定位重新阻擋 parent。 |
| 同 SHA 已有實作驗證 | PR #327 push run `50747249124` 的 `validate`、`db-migration-lifecycle`、`db-repository-tests` 均為 success | 這是候選 `4d780c02...` 的 CI 證據，不移植到本 helper 或舊 candidate。 |
| integration gate 已解除 | PR #327 的 pull-request run `50747256195` 在 `2026-12-21T07:14:55Z` 完成；`validate`、`db-migration-lifecycle`、`db-repository-tests` 均為 success（同 SHA `4d780c02...`） | 父卡已具備同 SHA review、完整 CI 與可達 merge；沒有待修 blocker、owner-side 程式工作或現行 next handoff。 |
| 本 helper PR #350 的 failure | `1ee202c...` 仍從修復前 gateway 基線執行 validate；run `50746673989` 的 failure 是舊 `RECEIPT_MISSING` 回歸 | 該文件 PR 的失敗不能推翻 parent 新候選的綠色 run，也不構成 parent dependency；本文件只保留診斷歷史。 |

本 dispatched worker 不跨 task 改寫 parent machine truth。Parent 的 concrete unblocked
next step 已完成同 SHA PR workflow，現僅指向 PR #327 的 merge／acceptance；Supervisor／GitHub
bus 已完成該 lifecycle；本 helper 不需要亦不得回寫 parent。

### F2 連續兩輪退修的定位與修正邊界

F2 不是產品或 parent candidate 缺陷，而是本 helper artifact 將歷史接回流程誤留成現行
指示。兩次唯讀審查的最小靜態重現，都是將上表第 16--31 行的已解除狀態，與舊版第
68--74 行「維持 `blocked`、merge `origin/dev`、產生新 candidate」並讀；再以
`ai-status.sh show FV1-VOICE-GATEWAY-DEV-2` 核對 parent 的同 SHA review、CI 和
integration/merge machine truth，兩者互相矛盾。

| F2 candidate | 審查觀察 | 本次修正邊界與結果 |
| --- | --- | --- |
| `6d61c428b9f8095a466c0b292ae5f28fd0184226` | 已記錄 `4d780c02` 接回，卻仍保留舊段落作為現行 parent 指令。 | 僅修本 artifact；不改 parent 或產品碼。 |
| `3f27555637ad7571574eb9786d76fdc7e6fbde68` | 仍以舊段落要求回退，故相同 F2 連續第二輪未消除。 | 下節明標為 `21ddacb2` 已完成的歷史流程；移除所有現行回退指令。本次 machine truth 顯示 parent 已 `done`，故唯一正確處置是保留歷史，不建立新的 parent next。 |

## F1 歷史最小重現與定位

以下是舊 parent candidate `21ddacb2` 與其基線當時的 Repository validation `validate`
失敗定位；它保留為 F1 的可重跑診斷，不表示目前 `4d780c02` parent 已失敗或仍待修復：

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| Gateway 重用 receipt 必須回傳原結果，且 payload 變更仍要得到 `BUSINESS_KEY_CONFLICT`（F1） | 首次在 `boundary.py:1844-1868` 用 stable `execution_ref=exec_*` 同時寫入 idempotency record 與 `_dispatch_receipts[(tenant, catalog, execution_ref)]`；完成後 `boundary.py:2105-2111` 傳入 `_to_operation_result()`（:315），而 `connectors/idempotency.py:228-230` 會把 record 的 `external_reference` 改成 provider `operation_ref`（例如 `op_alpha_1`）。舊重用端 `boundary.py:1667-1671` 卻直接以已改鍵的 `existing.external_reference` 查 receipt，並在 `:1689` 把它當作 `cached.execution_ref` 比較。 | 最小正式測試在候選 `8a1934f099ace7a26421c8732cfd083a3843eeea` 依序首次寫入 `exec_*` → 完成覆寫為 `op_alpha_1` → 同 business key、不同 payload 重用；查找 `op_alpha_1` 找不到僅以 `exec_*` 索引的 receipt，故在 hash 衝突判定前得到 `RECEIPT_MISSING`，不是 `BUSINESS_KEY_CONFLICT`。`python3 -B -m unittest tests.full_v1.voice.gateway_contract.test_dual_catalog_isolation.DualCatalogIsolationTest.test_operation_isolation_and_payload_conflict`（Python 3、本機，2026-12-21）exit 1，`test_dual_catalog_isolation.py:421` 實際 `RECEIPT_MISSING`。基線 `13ddc093` 的 run `50727589483` 有同一組 failure；舊 parent diff 不包含 `connectors/voice_gateway/`。後繼 `4d780c02` 已接回修復並有綠色同 SHA CI，詳見上表。 | 本機最小重現如左（1 failure / 1 test / 0.006s）；完整 `python3 -B -m unittest discover -s tests/full_v1/voice/gateway_contract -t .` exit 1（56 tests：1 failure、23 errors；皆沿此 `RECEIPT_MISSING` 路徑）。兩個舊同 SHA hosted runs 的 validate 都有 24 個 gateway-contract failure；`gh run view 50740200272 --job 156573370021 --log-failed`（exit 0）為 `24 failed, 3515 passed`，[PR run 50740200272](https://github.com/ajoe734/travel-ai-platform/actions/runs/50740200272/job/156573370021)。本 helper 的 PR #350 validate runs `50745043142` 與 `50745035528` 亦 failure；其他 jobs 狀態交 GitHub bus，不能當通過。 | VM 沒有 pytest／psycopg；此處只以正式 unittest 重現舊基線邏輯，不能推論目前 parent 失敗。不得以 mock 掉 receipt authority、直接重建交易或將 `UNKNOWN` 視為可重送。 |
| Parent 的獨立 PG 回歸與 review 證據保留 | Parent 只改 `services/voice/gateway_receipt.py`、`services/voice/service.py`、`specs/full_v1/voice/gateway-receipt.md`、兩份 gateway receipt test；`git diff --stat 13ddc093...21ddacb2` 顯示正好這五檔。 | `db-repository-tests` 與 `db-migration-lifecycle` 在 runs `50740191293`、`50740200272` 全部 success；同 SHA reviewer 已 approve。共用修復尚不可當成 parent candidate 的一部分。 | `gh pr view 327 --json headRefOid,statusCheckRollup`（exit 0）確認 PR head 為 `21ddacb2...`；`git diff --stat 13ddc093...21ddacb2`（exit 0）。 | 真實供應商仍是母卡外部驗收；本 helper 不宣稱已連通。 |

## 共用 gateway 歷史修復邊界

當時的實作單元只應擁有 `connectors/voice_gateway/boundary.py` 與受影響的
`tests/full_v1/voice/gateway_contract/`。修復必須在同一 `_dispatch_lock` 的原子路徑
保持下列不變條件：

1. `execution_ref` 是 immutable internal receipt key：首次 side-effect dispatch 以它保存完整
   authority 綁定與暫存 PENDING receipt，之後只以它定位原 receipt。provider
   `operation_ref`／idempotency `external_reference` 是可變的外部別名，必須與 internal key
   分開保存或經受驗證的 alias mapping 轉回同一 `execution_ref`；不得以別名覆蓋 receipt
   定位 key。
2. 重用先在同一 `_dispatch_lock` 用 stable internal key 找到 receipt，且先驗證 tenant、catalog、
   session、Thread、Case、grant、tool、business key、request hash；唯有全部吻合才可回傳。
   任何別名 mapping 也必須受同樣的 tenant/catalog 與 collision 檢查，重用絕不呼叫 executor。
3. receipt authority 成立後才比較 payload：相同 key 不同 payload 必須維持
   `BUSINESS_KEY_CONFLICT`；缺失或錯綁 receipt 是
   fail-closed，不得退化成重新派送。
4. 變更限於 `connectors/voice_gateway/boundary.py` 與受影響的
   `tests/full_v1/voice/gateway_contract/`；不修改 parent candidate 或產品碼以外的範圍。
   驗證至少涵蓋上述 24 個 gateway-contract 情境，並加入「首次成功後同 key 重用」及
   「同 key payload 衝突」的精確回歸；必須核對 executor 只呼叫一次、stable
   `execution_ref` 與 business key 不變、external alias 可查回同一 receipt，以及跨
   tenant/catalog/session/case/principal 拒絕。

## 已完成的父卡接回條件（僅適用 `21ddacb2` 歷史流程）

以下流程只解釋舊候選 `21ddacb2` 當時如何解除阻擋，已由 `4d780c02`、PR #327 的同 SHA
review／CI 與 merge 完成，不能當作現行指示：共用 gateway owner 實作 stable internal
`execution_ref` + validated external alias mapping；原 owner 正常 merge `origin/dev`（不
rebase 或改寫 `21ddacb2`）、重新驗證並提出新 candidate；新 candidate 再接受獨審、DB
jobs、完整 validate 與 required acceptance。本 artifact 不再要求 Supervisor 將此歷史流程
寫回 parent `next`，也不要求 parent 維持 `blocked` 或產生另一個 candidate。

本文件本身不修改產品行為、parent branch、AI status 以外的 machine truth 或任何
供應商設定。
