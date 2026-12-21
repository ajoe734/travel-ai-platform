# FV1-EXECUTION-TOOLS 的售後工具開放條件與整合順序

2026-12-21｜FV1-EXECUTION-TOOLS-UNBLOCK-PLANNING-DECISION｜Codex 提案，交 Antigravity 審查

依 [UCV-05 固定版](https://github.com/ajoe734/travel-ai-platform/blob/20d55580c830a55f6616b92825ba7850fe0ca8d8/docs/collaboration/unified-conversation-implementation-tasks.md) 與 ADR 0001–0003，文字與語音共用一個 Agent。改期、取消、退款均保留在父卡驗收內。現有規格已決定交易責任，剩下的是共用契約、執行入口與 CI 的整合順序，無需商家再決定退款政策。

## 父卡接續順序

1. **可先做**。以父分支 `0e9cb36d7cb51360450d5b7f9208fdbe88a27cd3` 的 `services/aftercare/thread_tools.py` 為準，在 `tests/full_v1/aftercare/test_thread_tools.py` 逐項核對三種操作的 `check_selection` 與 `submit_remedy`，補缺少的正反例。以伺服器選定試算為準，跨租戶、換版、撤權、過期或 owner 改變須在外送前拒絕。維持 `services/execution/travel_tools.py` 的 `TOOLS` 白名單，未接通的工具在模型及 Gateway 均不得曝光。
2. **等共用入口合入 dev**。Codex2 的 [#321](https://github.com/ajoe734/travel-ai-platform/pull/321)（`7cfae1a2`）維護 shared schema 與 `thread_scope.py` 的 `PROPOSAL_TOOL_BY_OPERATION`、`check_tool_result`。[#316](https://github.com/ajoe734/travel-ai-platform/pull/316)（`8a920bfe`）的 `services/conversations/agent.py:run_turn` 目前依訂位核對交易。兩者合入後由父卡在這個入口依正式 operation 分派新提案及舊收據查核，保留訂位路徑。不得把售後交給訂位 fallback、唯讀工具或另一個語音執行器。
3. **逐項開放**。`aftercare.reschedule`、`aftercare.cancel`、`aftercare.refund` 各自只配對同名加 `.propose` 的工具。重新載入 tenant、身分與 grant、渠道能力、Case／Work、資源、政策、同意與批准內容、兩種 owner 及期限。退款限原訂單原付款途徑。核對提案版本、request hash、task、原 business key 與正式結果，寫入 Thread 並投影原案後，才可同步更新模型 catalog 與 `gateway_tools` 的 MUTATE 分類。僅增補描述會讓目前的 Gateway 把非訂位工具歸成 READ。

父卡保留四項驗收。跨渠道重建原案且隔離他案（context_policy），偽造或過期提案零外送（trusted_execution），重放同鍵、PENDING 等待、UNKNOWN 查原筆並比對外呼次數、DB 和分階段收據（operation_once），重啟、撤權及人工接續沿用原流程並記錄耐久缺口（durable_gap）。

## 共用 CI 阻塞與責任

#316、#321 的 validate 均失敗。請 Supervisor 核對現有修復卡並指定唯一寫入者，明列 `connectors/voice_gateway/boundary.py` 與 `tests/full_v1/voice/gateway_contract/`。父卡及上述兩張卡均不擴權。[#327](https://github.com/ajoe734/travel-ai-platform/pull/327)（`7d01ca73`）處理語音收據投影，與本次 dev 比對未改 boundary，不能據此解除阻塞。

在 dev 的 `_handle_tool_proposal` 第 1668 行，重放直接用 external_reference 查 dispatch receipt。外部別名與內部 execution_ref 不同時，查找先於 payload 衝突檢查失敗。修復者應核對第 807–830 行的別名解析及第 1689、1701 行的回執與 call_id 綁定，保留租戶、catalog、session、grant 與內容驗證。原請求重放須取同一收據且不重派，換內容須回 BUSINESS_KEY_CONFLICT，確實無回執仍拒絕。修復合入後重驗兩個 PR 與 dev 的合併結果，變更候選 SHA 須重審及重跑 CI。

## 驗收證據

| 驗收項 | 依據與結果 | 限制 |
| --- | --- | --- |
| 決策、範圍與父卡下一步 | 依上述固定版本以 git show 核對 UCV-05、run_turn、check_tool_result、gateway_tools 與售後入口。本次 dispatch 禁止跨卡寫入，父卡 note 遭拒。由本卡 handoff 交 Supervisor 透過父卡解阻流程回寫第 1 步，保留第 2 步的合入條件。 | 本卡僅規劃，沒有產品修正版。 |
| 共用失敗定位 | dev `13ddc093a2ac2abb2fcf60b935d97b6ca831f53b` 執行 `python3 -m unittest discover -s tests/full_v1/voice/gateway_contract`，exit 1。56 例中 23 個 RECEIPT_MISSING 錯誤，另 1 例以該錯誤遮蔽 BUSINESS_KEY_CONFLICT。 | 基線重現，未修復。 |
| 文件與交付 | `python3 scripts/validate_repository.py`、`git diff --cached --check` 均 exit 0。完整 commit、遠端及 PR head 對照記於本卡 handoff。 | 未執行產品整合、PG、瀏覽器、真實渠道或部署。候選 CI 另計。 |
