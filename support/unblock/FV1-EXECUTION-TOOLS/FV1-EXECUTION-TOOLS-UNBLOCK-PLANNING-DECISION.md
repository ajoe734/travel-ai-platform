# FV1-EXECUTION-TOOLS 的售後工具開放條件與整合順序

2026-12-21｜FV1-EXECUTION-TOOLS-UNBLOCK-PLANNING-DECISION｜Codex 提案，交 Antigravity 審查

依 [UCV-05 固定版](https://github.com/ajoe734/travel-ai-platform/blob/20d55580c830a55f6616b92825ba7850fe0ca8d8/docs/collaboration/unified-conversation-implementation-tasks.md) 與 ADR 0001–0003，文字與語音共用一個 Agent。改期、取消、退款均保留在父卡驗收內。現有規格已決定交易責任，剩下的是共用契約、執行入口與 CI 的整合順序，無需商家再決定退款政策。

## 父卡接續順序

1. **可先做**。以父分支 `0e9cb36d7cb51360450d5b7f9208fdbe88a27cd3` 的 `services/aftercare/thread_tools.py` 為準，在 `tests/full_v1/aftercare/test_thread_tools.py` 逐項核對三種操作的 `check_selection` 與 `submit_remedy`，補缺少的正反例。以伺服器選定試算為準，跨租戶、換版、撤權、過期或 owner 改變須在外送前拒絕。維持 `services/execution/travel_tools.py` 的 `TOOLS` 白名單，未接通的工具在模型及 Gateway 均不得曝光。
2. **等共用入口合入 dev**。Codex2 的 [#321](https://github.com/ajoe734/travel-ai-platform/pull/321)（`7cfae1a2`）維護 shared schema 與 `specs/full_v1/shared/thread_scope.py` 的 `PROPOSAL_TOOL_BY_OPERATION`、`check_tool_result`。[#316](https://github.com/ajoe734/travel-ai-platform/pull/316)（`c77771ac`）的 `services/conversations/agent.py:run_turn` 目前依訂位核對交易。兩者合入後由父卡在這個入口依正式 operation 分派新提案及舊收據查核，保留訂位路徑。不得把售後交給訂位 fallback、唯讀工具或另一個語音執行器。
3. **逐項開放**。`aftercare.reschedule`、`aftercare.cancel`、`aftercare.refund` 各自只配對同名加 `.propose` 的工具。重新載入 tenant、身分與 grant、渠道能力、Case／Work、資源、政策、同意與批准內容、兩種 owner 及期限。退款限原訂單原付款途徑。核對提案版本、request hash、task、原 business key 與正式結果，寫入 Thread 並投影原案後，才可同步更新模型 catalog 與 `gateway_tools` 的 MUTATE 分類。僅增補描述會讓目前的 Gateway 把非訂位工具歸成 READ。

父卡保留四項驗收。跨渠道重建原案且隔離他案（context_policy），偽造或過期提案零外送（trusted_execution），重放同鍵、PENDING 等待、UNKNOWN 查原筆並比對外呼次數、DB 和分階段收據（operation_once），重啟、撤權及人工接續沿用原流程並記錄耐久缺口（durable_gap）。

## 共用收據修復與父卡狀態

舊候選 `f0fd0289513a02738cbe1d9714cbc1480272480e` 的 [#334 validate](https://github.com/ajoe734/travel-ai-platform/actions/runs/50735983773/job/156560237541) 在語音契約失敗。原先建議修改 Gateway，追查後確認是 #293 讓 `IdempotencyStore.update_result` 把內部 execution_ref 換成外部 operation_ref。`connectors/voice_gateway/boundary.py` 的 `_handle_tool_proposal` 重播時因而找不到原收據，早於內容比對就拒絕。

[#346](https://github.com/ajoe734/travel-ai-platform/pull/346)（`e6bb498621d2ebe87a4a95e8faa2c897306bafa0`）已在 `connectors/idempotency.py` 預設保留收據鍵，僅由 `connectors/providers/controlled.py` 的查核路徑指定 `update_external_reference=True`。保留原收據授權與 call_id 綁定，無須另派 boundary 修復。#327 的收據投影也已合入。核對時 #321、#316 仍開啟，父卡維持 blocked、等待 Codex2。三項接續決議依上節執行，兩張 PR 各自仍須驗證合入結果。

## 驗收證據

舊候選正常合併 dev `fcbcee09d8f86591640a522a4ae2615f7bbcfdc6` 得 `421167af86e1162e0b9ee02bdd10933b9a702136`，以下新版測試使用此合併結果。後續僅修訂本文件，最終 SHA、遠端、PR 與兩組 CI 由本卡 handoff 對照。

| 驗收項 | 依據與結果 | 限制 |
| --- | --- | --- |
| 決策、範圍與父卡下一步 | 以 git show 核對固定版 UCV-05、父分支的 check_selection、submit_remedy、gateway_tools、#321 的對應表與 check_tool_result、#316 的 run_turn 與 _match。原 #316 基線為 8a920bfe，新版仍核對 book。 | 跨卡 note 被 dispatch 拒絕。請 Supervisor 於合入前依上節更新父卡接續文字，保留 blocked 與 Codex2，移除已解決的共用故障。 |
| 同鍵換內容 | `python3 -m unittest discover -s tests/full_v1/voice/gateway_contract -k test_operation_isolation_and_payload_conflict` 舊版 exit 1，RECEIPT_MISSING 遮蔽 BUSINESS_KEY_CONFLICT。新版 exit 0，確認後者。 | 正式 Gateway 邏輯，外部執行模擬。 |
| 收據重播與隔離 | 上述命令移除 -k 與篩選詞，dev 13ddc093 舊基線 23 錯誤、1 失敗，exit 1。新版 56 通過，exit 0，含同收據重用、跨 catalog 隔離及 call_id 換鍵拒絕。 | 單例已含在 56 例內。 |
| 供應商查核與收據投影 | `python -m pytest -q tests/full_v1/connectors/test_controlled_provider_adapter.py tests/full_v1/voice/test_gateway_receipt.py`，使用 /tmp/fvenv，31 通過、2 棄用警告，exit 0。含預設保留鍵、查核更新 reference 及撤權拒絕。 | 系統 Python 缺 pytest，改用既有環境。未接真實供應商。 |
| 文件與交付 | `python3 scripts/validate_repository.py`、`git diff --cached --check` 及相對 dev 的單檔差異核對，結果見交接。 | 本卡不執行父卡整合、當地 PG、瀏覽器、真實交易或部署。 |
