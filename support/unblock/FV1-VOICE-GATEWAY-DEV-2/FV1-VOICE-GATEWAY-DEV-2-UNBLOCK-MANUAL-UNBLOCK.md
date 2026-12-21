# FV1-VOICE-GATEWAY-DEV-2 手動解阻定位

## 結論

父卡的候選 `21ddacb2ecbdc61dd947be14c4d878a2bf1cf1ed`、PR #327 與同 SHA
獨立審查均已完成；其 PostgreSQL jobs 亦成功。唯一未通過的必要 gate 是共用
`VoiceGatewayBoundary` 的重用收據快取缺陷。它已存在於父卡的基線
`13ddc093a2ac2abb2fcf60b935d97b6ca831f53b`，不在父卡五個 write scopes 內，
不可藉由改寫已審候選或在父卡範圍外塞入修復來解除。

本 helper 只交付可重跑定位與接回條件；共用 gateway 的 owner 必須另以新候選
修復、獨審並讓同 SHA CI 綠燈，之後父卡才可從原候選接回並重新跑必要 validate。

## 2026-12-21 解阻複核

上述結論適用於舊 parent candidate
`21ddacb2ecbdc61dd947be14c4d878a2bf1cf1ed`；它不是目前 parent 的狀態。
共用 gateway 修復已接入 parent branch 的新候選
`4d780c02d8f920c8f14c91740d77801b0ee5c61a`（PR #327）。因此 parent 不再因 F1
等待另一個產品修復，machine truth 正確處於 `integrating`，而非 `blocked`。

| 複核項目 | 證據（2026-12-21） | 結論／下一步 |
| --- | --- | --- |
| F1 共用 gateway 修復已接回 | parent task `next` 記錄 stable `execution_ref`／validated alias 的重用查核；PR #327 head 為 `4d780c02...` | 不要以舊 `21ddacb2` 或本 helper 的舊定位重新阻擋 parent。 |
| 同 SHA 已有實作驗證 | PR #327 push run `50747249124` 的 `validate`、`db-migration-lifecycle`、`db-repository-tests` 均為 success | 這是候選 `4d780c02...` 的 CI 證據，不移植到本 helper 或舊 candidate。 |
| integration gate 已解除 | PR #327 的 pull-request run `50747256195` 在 `2026-12-21T07:14:55Z` 完成；`validate`、`db-migration-lifecycle`、`db-repository-tests` 均為 success（同 SHA `4d780c02...`） | 父卡已具備同 SHA review 與完整 CI；剩餘動作僅是 GitHub bus 的 merge／acceptance lifecycle，沒有待修 blocker 或 owner-side 程式工作。 |
| 本 helper PR #350 的 failure | `1ee202c...` 仍從修復前 gateway 基線執行 validate；run `50746673989` 的 failure 是舊 `RECEIPT_MISSING` 回歸 | 該文件 PR 的失敗不能推翻 parent 新候選的綠色 run，也不構成 parent dependency；本文件只保留診斷歷史。 |

本 dispatched worker 不跨 task 改寫 parent machine truth。Parent 的 concrete unblocked
next step 已完成同 SHA PR workflow，現僅指向 PR #327 的 merge／acceptance；Supervisor／GitHub
bus 依該 lifecycle 更新即可。

## 最小重現與定位

CI 的 Repository validation `validate` job 在 parent candidate 與基線都失敗：

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| Gateway 重用 receipt 必須回傳原結果，且 payload 變更仍要得到 `BUSINESS_KEY_CONFLICT`（F1） | 首次在 `boundary.py:1844-1868` 用 stable `execution_ref=exec_*` 同時寫入 idempotency record 與 `_dispatch_receipts[(tenant, catalog, execution_ref)]`；完成後 `boundary.py:2105-2111` 傳入 `_to_operation_result()`（:315），而 `connectors/idempotency.py:228-230` 會把 record 的 `external_reference` 改成 provider `operation_ref`（例如 `op_alpha_1`）。重用端 `boundary.py:1667-1671` 卻直接以已改鍵的 `existing.external_reference` 查 receipt，並在 `:1689` 把它當作 `cached.execution_ref` 比較。 | 最小正式測試在候選 `8a1934f099ace7a26421c8732cfd083a3843eeea` 依序首次寫入 `exec_*` → 完成覆寫為 `op_alpha_1` → 同 business key、不同 payload 重用；查找 `op_alpha_1` 找不到僅以 `exec_*` 索引的 receipt，故在 hash 衝突判定前得到 `RECEIPT_MISSING`，不是 `BUSINESS_KEY_CONFLICT`。`python3 -B -m unittest tests.full_v1.voice.gateway_contract.test_dual_catalog_isolation.DualCatalogIsolationTest.test_operation_isolation_and_payload_conflict`（Python 3、本機，2026-12-21）exit 1，`test_dual_catalog_isolation.py:421` 實際 `RECEIPT_MISSING`。基線 `13ddc093` 的 run `50727589483` 有同一組 failure；parent diff 不包含 `connectors/voice_gateway/`。尚無修正版。 | 本機最小重現如左（1 failure / 1 test / 0.006s）；完整 `python3 -B -m unittest discover -s tests/full_v1/voice/gateway_contract -t .` exit 1（56 tests：1 failure、23 errors；皆沿此 `RECEIPT_MISSING` 路徑）。兩個同 SHA hosted runs 的 validate 都有 24 個 gateway-contract failure；`gh run view 50740200272 --job 156573370021 --log-failed`（exit 0）為 `24 failed, 3515 passed`，[PR run 50740200272](https://github.com/ajoe734/travel-ai-platform/actions/runs/50740200272/job/156573370021)。本 helper 的 PR #350 validate runs `50745043142` 與 `50745035528` 亦 failure；其他 jobs 狀態交 GitHub bus，不能當通過。 | VM 沒有 pytest／psycopg；此處只以正式 unittest 重現邏輯，完整修正驗收仍須受影響 gateway-contract suite 與 hosted validation。不得以 mock 掉 receipt authority、直接重建交易或將 `UNKNOWN` 視為可重送。 |
| Parent 的獨立 PG 回歸與 review 證據保留 | Parent 只改 `services/voice/gateway_receipt.py`、`services/voice/service.py`、`specs/full_v1/voice/gateway-receipt.md`、兩份 gateway receipt test；`git diff --stat 13ddc093...21ddacb2` 顯示正好這五檔。 | `db-repository-tests` 與 `db-migration-lifecycle` 在 runs `50740191293`、`50740200272` 全部 success；同 SHA reviewer 已 approve。共用修復尚不可當成 parent candidate 的一部分。 | `gh pr view 327 --json headRefOid,statusCheckRollup`（exit 0）確認 PR head 為 `21ddacb2...`；`git diff --stat 13ddc093...21ddacb2`（exit 0）。 | 真實供應商仍是母卡外部驗收；本 helper 不宣稱已連通。 |

## 共用 gateway 修復邊界

下一個實作單元只應擁有 `connectors/voice_gateway/boundary.py` 與受影響的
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

## 父卡接回條件

父卡維持 `blocked`，等待共用 gateway 修復的綠色同 SHA CI。Supervisor 應將本段的
「stable internal execution_ref + validated external alias mapping」小修復單元同步到父卡
`next`；本 dispatched worker 不跨卡寫入 machine truth。修復合入 `dev` 後，由
`FV1-VOICE-GATEWAY-DEV-2` 原 owner 在原 branch 正常 merge `origin/dev`（不 rebase、
不改寫 `21ddacb2`），重新驗證 gateway receipt 範圍並產生新 candidate；舊同 SHA review
與 CI 不可沿用。新 candidate 必須重新獨審，並確認 DB jobs、完整 validate 與 parent
required acceptance 均對應新 SHA。

本文件本身不修改產品行為、parent branch、AI status 以外的 machine truth 或任何
供應商設定。
