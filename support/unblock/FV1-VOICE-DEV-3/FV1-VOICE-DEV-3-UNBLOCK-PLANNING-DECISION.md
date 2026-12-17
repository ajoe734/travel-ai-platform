# FV1-VOICE-DEV-3 的還原演練阻塞決策

2026-12-17 · FV1-VOICE-DEV-3-UNBLOCK-PLANNING-DECISION · Codex → Antigravity2

## 決策與責任

沿用 [FR-05、FR-10](../../../docs/sa/sa-v1.0.md) 與[產品基線](../../../docs/project/current-decisions.md)。指定來源提供正式報價，轉接以實際結果為準。無新增商業決策。還原演練的合成資料由 FV1-RECOVERY-DEV-3 [#88](https://github.com/ajoe734/travel-ai-platform/pull/88) 統一修復，與 #80 共用。語音卡維持六檔範圍，不放寬接單 API、不略過演練。

保留 [#79](https://github.com/ajoe734/travel-ai-platform/pull/79) 的 `d4ddb18d3a9ba1e5fc333e294f273e764e4352ba`。依該版 `specs/full_v1/voice/transfer_followup.md`，VoiceService.request_transfer 無值班及 apply_transfer_result 失敗時保留原案與單一待辦，無授權僅限原通話，只有確認接通才能移交。FV1-VOICE 仍負責正式訂位、渠道身分與實機驗收。

## 父卡接續

1. #88 尚待合入 dev。Supervisor 確認合入版本包含報價及發布修復後，讓 #79 針對包含該修復的最新 dev 產生新合併檢查。核對 base、head 與實測合併樹，重跑舊失敗 run 無法納入新基線。
2. Codex 核對 validate、db-migration-lifecycle、db-repository-tests，確認完整備份、還原、重啟查核均執行，UNKNOWN 先查核且 PENDING 保持分離。連同語音無值班、重播、跨租戶及接通回歸交 Antigravity2 獨審。若需更新分支才可重驗，由原 owner 依候選流程普通合併 dev，新 SHA 重新交審及 CI。
3. 若仍失敗，以新 run、步驟與錯誤定位。演練資料問題回報 FV1-RECOVERY-DEV-3，語音回歸由父卡修復。兩張 PR 各自取得同版證據。

## 核對紀錄

| 驗收項 | 依據與結果 | 重查方式與限制 |
| --- | --- | --- |
| 定位舊契約 | dev `a47b43d` 與 #79 合併樹 `797e5fca`。scripts/full_v1_recovery.py:993 多傳 session_id、unit_price_minor_units、currency、currency_scale_ref，缺 product_id。services/fulfillment/service.py:95 的 FulfillmentService.accept_order 從 catalog.quote 取價。 | [#79 DB](https://github.com/ajoe734/travel-ai-platform/actions/runs/50081471690/job/154403105832) 220 通過、1 失敗，test_full_backup_restore_and_restart_reconciliation_rehearsal 在 seed_synthetic_operations 中止。 |
| 修復歸屬與範圍 | #88 `80f10a33f42ef90339998319285b0a4f2c883b7a` 的 _accept_booking 傳 product_id，來源及重啟共用租戶 catalog，發布補 StoreSession、來源同意與提案批准。 | [#88 PR CI](https://github.com/ajoe734/travel-ai-platform/actions/runs/50086792951/job/154421955176) DB 216 通過。此結果僅涵蓋 #88。 |
| 父卡接回 | `git merge-tree --write-tree 80f10a3 d4ddb18` 退出 0，樹 `10b59647`。以 python3 ast 讀取兩樹唯一 accept_order 呼叫的 keywords，比對正式方法 kwonlyargs，舊樹差異如首列，新樹完全一致，退出 0。 | 僅靜態核對。未在 VM 執行合併樹 PG、實機、供應商或部署。 |
| 文件交付 | `python3 scripts/validate_repository.py`、`git diff --cached --check` 退出 0。 | 本卡只交決策文件。提交、遠端分支、PR 與父卡 next 由 ai-status.sh 同卡交接紀錄追溯。 |
