# FV1-INTEGRATE-THREAD-DEV-2 重連驗收與共用收據修復分工

2026-12-21 · FV1-INTEGRATE-THREAD-DEV-2-UNBLOCK-PLANNING-DECISION · Codex 提交，Codex2 獨審

## 最終決策與父卡狀態

共用收據回歸已由 [#346](https://github.com/ajoe734/travel-ai-platform/pull/346)
合入 dev（`e6bb498621d2ebe87a4a95e8faa2c897306bafa0`）。HTTP 重播契約維持原樣。
父卡 [#318](https://github.com/ajoe734/travel-ai-platform/pull/318) 已合併，機器狀態為
`done`。下方舊版的 blocked、指派與重送條件均已解除。父卡不重開、不重送。
FV1-INTEGRATE-THREAD 可直接引用下列重連與撤權證據核對 `application_path`、
`environment_isolation`，渠道及真實環境仍須另驗。

- `connectors/idempotency.py` 的 `IdempotencyStore.update_result` 預設
  `update_external_reference=False`，只更新結果，保留原 `external_reference` 與
  `created_count`。語音 gateway 沿用預設值，以原 `execution_ref` 找回派送收據。
- `connectors/providers/controlled.py` 的 `ControlledProviderAdapter` 在派送與查核後
  都明示 `update_external_reference=True`，以非空白字串更新參照。
  `_transport.lookup` 使用紀錄當下的 `external_reference`，UNKNOWN 先查核，不重派。

### 本輪驗收

| 項目 | 證據與結果 | 驗證範圍 |
| --- | --- | --- |
| #318 最終交付 | 獨審與 CI 候選 `4197528da4f80b959b6e2bd889594bd78c3e381c` 含 #346，合併為 `59fec887af2c9393648cbdae54dc475c61b560aa` | `git merge-base --is-ancestor` 核對 #346 → 候選及 #318 合併 → 本輪基線均 exit 0。[同版 CI](https://github.com/ajoe734/travel-ai-platform/actions/runs/50749667651) 的 validate、db-repository-tests、db-migration-lifecycle 均成功 |
| 重連與撤權 | `tests/db/full_v1_application/test_decision_reconnect.py` 的 `test_approved_decision_reconnect_and_revoked_replay` 在批准 200 後重建 Application 與 repository，重播得 409 DECISION_NOT_PENDING，撤銷登入後得 401 SESSION_INVALID。兩次都以 tenant、work 比對原始 `_snapshot`，工作、批准、授權與使用紀錄、GROUP／ACTION 及業務鍵均未變 | [#318 hosted PG](https://github.com/ajoe734/travel-ai-platform/actions/runs/50749667651/job/156603445415) 日誌含該檔，整組 1055 passed、598 warnings。測試檔與本輪基線相同，VM 未另啟 PG |
| 收據回歸 | 下方舊版最小反例由失敗轉通過，語音契約 56 項通過。以 pytest 執行 `tests/full_v1/connectors/test_controlled_provider_adapter.py`，27 項通過 | 同步基線 `f97b5a8f5a5e5e9c2526fc2cbc60daceb03b3945`，下方兩條 unittest 及 `/tmp/fv1dev2-env/bin/python -m pytest -q tests/full_v1/connectors/test_controlled_provider_adapter.py` 均 exit 0。外部工具及 provider 為模擬 |
| 規劃交接 | [#328 舊版 validate 失敗](https://github.com/ajoe734/travel-ai-platform/actions/runs/50733586146/job/156552829580)，保留原判斷與分流歷史。本輪只更新本文 | 以 `git diff --check`、兩條相對連結及 `python3 scripts/validate_repository.py` 核對。新版 SHA、推送及 PR head 見 #328 與本卡 handoff，須由 Codex2 重新獨審並取得同版完整 CI |

## 歷史紀錄（#328 舊候選 1e4d3b280a5c6de0c1a9132afa68d431e56d1256）

### 當時決策與接回條件

保留 [#318](https://github.com/ajoe734/travel-ai-platform/pull/318) 已審候選
`ac5637167c2e9984e32f91590b8e8cb3b2e266d0`，父卡維持 blocked。HTTP 決策重播契約不變。
父卡唯一寫入範圍是 `tests/db/full_v1_application/test_decision_reconnect.py`。
首次批准成功後重建 Application 與 repository，原請求須回 409 DECISION_NOT_PENDING，
撤銷登入後須回 401 SESSION_INVALID。兩次均依 tenant、work 比對完整快照，保留原批准、
執行授權及 GROUP／ACTION 的識別碼與 business_key。不得改為成功重送或放寬快照比對。

1. 請 Supervisor 將本案與 [#325](https://github.com/ajoe734/travel-ai-platform/pull/325) 的同一回歸併案排程。
   先查既有修復卡與寫入衝突，若尚未指派，請登錄由 #293 原 owner Codex2 單獨修復、另派獨審。
   建議授權下列兩個 connector 檔及相應語音、provider 回歸測試。FV1-VOICE-GATEWAY-DEV-2
   的投影範圍也未涵蓋兩檔。此處僅分流，尚待 Supervisor 落實指派。
2. 修復合入 dev 後，核對 #318 的 PR 合併測試確實含修復，取得該版 validate、
   db-repository-tests、db-migration-lifecycle 全綠及 GitHub bus 同版紀錄後再恢復整合。
   重跑舊快照無法驗證修復。如須換 head，原 owner 先依流程重開候選、合併 origin/dev、
   普通推送，再對新 SHA 獨審與 CI。
3. #318 合併後另記 merge SHA，將重連與撤權證據接回 FV1-INTEGRATE-THREAD 的
   application_path、environment_isolation。渠道整合及真實環境驗收仍須另驗。

### 收據遺失的觸發條件

`connectors/voice_gateway/boundary.py` 的 `_handle_tool_proposal` 以 execution_ref
預留派送收據。若工具回傳不同的外部參照，`connectors/idempotency.py:228–230`
的 `IdempotencyStore.update_result` 會以該值覆寫 external_reference。
重播時 boundary.py:1667–1671 依 tenant、catalog 及新參照找不到原收據，
在核對歸屬與比較內容前即回 RECEIPT_MISSING。

依[語音契約 V1-AT-017](../../../docs/sd/voice-gateway-boundary.md)及
[ADR 0002](../../../docs/adr/0002-external-results-and-evidence.md)，語音每條結果更新路徑都須保留原派送索引，
外部結果仍可查核。`connectors/providers/controlled.py:214` 依更新後的參照 lookup，
不可全域取消更新。修復驗收涵蓋成功重播、UNKNOWN 先查核且不重派、同權異內容衝突、
跨租戶／目錄／會話拒絕、真缺收據拒絕及 provider 查核與快照還原。

### 當時驗收證據

| 項目 | 依據與結果 | 驗證方式與限制 |
| --- | --- | --- |
| 父卡範圍 | #318 僅新增上述測試，與 dev 的 connectors 及語音契約測試無差異 | gh pr view 318 及 git diff ac563716 HEAD -- connectors tests/full_v1/voice/gateway_contract 均 exit 0。[既有 PG](https://github.com/ajoe734/travel-ai-platform/actions/runs/50724028233/job/156522592780) 與 migration 通過，[validate](https://github.com/ajoe734/travel-ai-platform/actions/runs/50724028233/job/156522592779) 失敗。本輪未重跑 PG |
| 最小反例 | dev 13ddc093a2ac2abb2fcf60b935d97b6ca831f53b 的 test_dual_catalog_isolation.py:421 預期 BUSINESS_KEY_CONFLICT，實得 RECEIPT_MISSING | 下列第一條命令 exit 1。合成工具結果，走正式 gateway |
| 回歸分流 | #293 前 427bb8da 56 通過，exit 0。合入 1dbf643a、#318 ac563716、dev 13ddc093 各 32 通過、1 failure、23 errors，exit 1 | 前三版分別以 git archive 解出，與 dev 各跑第二條命令。排序後的 FAIL／ERROR 清單一致。尚無修正版可驗 |
| 規劃交接 | 本文限定修復邊界及父卡接回順序 | 文件無產品前後版差異。本文候選、PR、靜態檢查及父卡更新以兩卡機器紀錄追溯 |

```sh
python3 -m unittest tests.full_v1.voice.gateway_contract.test_dual_catalog_isolation.DualCatalogIsolationTest.test_operation_isolation_and_payload_conflict
python3 -m unittest discover -s tests/full_v1/voice/gateway_contract
```
