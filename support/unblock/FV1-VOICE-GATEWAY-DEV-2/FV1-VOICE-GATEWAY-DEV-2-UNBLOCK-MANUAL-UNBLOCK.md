# FV1-VOICE-GATEWAY-DEV-2 手動解阻定位

## 結論

父卡的候選 `21ddacb2ecbdc61dd947be14c4d878a2bf1cf1ed`、PR #327 與同 SHA
獨立審查均已完成；其 PostgreSQL jobs 亦成功。唯一未通過的必要 gate 是共用
`VoiceGatewayBoundary` 的重用收據快取缺陷。它已存在於父卡的基線
`13ddc093a2ac2abb2fcf60b935d97b6ca831f53b`，不在父卡五個 write scopes 內，
不可藉由改寫已審候選或在父卡範圍外塞入修復來解除。

本 helper 只交付可重跑定位與接回條件；共用 gateway 的 owner 必須另以新候選
修復、獨審並讓同 SHA CI 綠燈，之後父卡才可從原候選接回並重新跑必要 validate。

## 最小重現與定位

CI 的 Repository validation `validate` job 在 parent candidate 與基線都失敗：

| Finding／驗收項 | 原始碼依據與修改位置 | 舊版重現 → 修正版結果 | 命令、退出碼、執行版本與證據位置 | 未驗項與具體限制 |
| --- | --- | --- | --- | --- |
| Gateway 重用 receipt 必須回傳原結果，且 payload 變更仍要得到 `BUSINESS_KEY_CONFLICT` | `connectors/voice_gateway/boundary.py:1661-1717` 以 `existing.external_reference` 尋找 `_dispatch_receipts`；該 receipt 的權威 key 由 `boundary.py:669-741` 建立，首次派送在 `boundary.py:1845-1874` 寫入 idempotency 與 receipt。 | 兩個同 SHA hosted runs 都有 24 個 gateway-contract failure，最早皆為 `boundary.py:1671` 的 `RECEIPT_MISSING: cached receipt missing for reused operation`。其中 payload 衝突案例因此錯得到 `RECEIPT_MISSING`，而非預期 `BUSINESS_KEY_CONFLICT`。基線 `13ddc093` 的 run `50727589483` 已有相同 failure；parent diff 不包含 `connectors/voice_gateway/`。尚無修正版，必須由共用 gateway 修復後重新驗證。 | `gh run view 50740200272 --job 156573370021 --log-failed`（exit 0）顯示 `24 failed, 3515 passed`；[PR run 50740200272](https://github.com/ajoe734/travel-ai-platform/actions/runs/50740200272/job/156573370021)。同 SHA run `50740191293` 有同結果。靜態定位：`sed -n '1560,1760p' connectors/voice_gateway/boundary.py`。 | VM 沒有 pytest／psycopg；此條的正式重現與修正驗收使用 hosted validation。不得以 mock 掉 receipt authority、直接重建交易或將 `UNKNOWN` 視為可重送。 |
| Parent 的獨立 PG 回歸與 review 證據保留 | Parent 只改 `services/voice/gateway_receipt.py`、`services/voice/service.py`、`specs/full_v1/voice/gateway-receipt.md`、兩份 gateway receipt test；`git diff --stat 13ddc093...21ddacb2` 顯示正好這五檔。 | `db-repository-tests` 與 `db-migration-lifecycle` 在 runs `50740191293`、`50740200272` 全部 success；同 SHA reviewer 已 approve。共用修復尚不可當成 parent candidate 的一部分。 | `gh pr view 327 --json headRefOid,statusCheckRollup`（exit 0）確認 PR head 為 `21ddacb2...`；`git diff --stat 13ddc093...21ddacb2`（exit 0）。 | 真實供應商仍是母卡外部驗收；本 helper 不宣稱已連通。 |

## 共用 gateway 修復邊界

下一個實作單元只應擁有 `connectors/voice_gateway/boundary.py` 與受影響的
`tests/full_v1/voice/gateway_contract/`。修復必須在同一 `_dispatch_lock` 的原子路徑
保持下列不變條件：

1. 首次 side-effect dispatch 先保存 stable `execution_ref`、完整 authority 綁定與暫存
   PENDING receipt；重用只讀取這筆原 receipt，絕不呼叫 executor。
2. 以 idempotency `external_reference` 查到的 receipt 必須與 tenant、catalog、session、
   Thread、Case、grant、tool、business key、request hash 逐項吻合，才可回傳。
3. 相同 key 不同 payload 必須維持 `BUSINESS_KEY_CONFLICT`；缺失或錯綁 receipt 是
   fail-closed，不得退化成重新派送。
4. 驗證至少涵蓋上述 24 個 gateway-contract 情境，並加入「首次成功後同 key 重用」及
   「同 key payload 衝突」的精確回歸；必須核對 executor 只呼叫一次、原 operation／
   business key 不變，以及跨 tenant/catalog/session/case/principal 拒絕。

## 父卡接回條件

父卡維持 `blocked`，等待共用 gateway 修復的綠色同 SHA CI。修復合入 `dev` 後，由
`FV1-VOICE-GATEWAY-DEV-2` 原 owner 在原 branch 正常 merge `origin/dev`（不 rebase、
不改寫 `21ddacb2`），重新驗證 gateway receipt 範圍並產生新 candidate；舊同 SHA review
與 CI 不可沿用。新 candidate 必須重新獨審，並確認 DB jobs、完整 validate 與 parent
required acceptance 均對應新 SHA。

本文件本身不修改產品行為、parent branch、AI status 以外的 machine truth 或任何
供應商設定。
