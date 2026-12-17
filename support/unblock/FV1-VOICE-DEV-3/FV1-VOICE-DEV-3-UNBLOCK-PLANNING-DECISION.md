# FV1-VOICE-DEV-3 的還原演練阻塞決策

2026-12-17 · FV1-VOICE-DEV-3-UNBLOCK-PLANNING-DECISION · Codex → Antigravity2

## 決策與責任

沿用 [FR-05、FR-10](../../../docs/sa/sa-v1.0.md) 與[產品基線](../../../docs/project/current-decisions.md)。指定來源提供正式報價，轉接以實際結果為準。無新增商業決策。還原演練的合成資料由 FV1-RECOVERY-DEV-3 [#88](https://github.com/ajoe734/travel-ai-platform/pull/88) 統一修復，與 #80 共用。語音卡維持六檔範圍，不放寬接單 API、不略過演練。

保留 [#79](https://github.com/ajoe734/travel-ai-platform/pull/79) 的 `d4ddb18d3a9ba1e5fc333e294f273e764e4352ba`。依該版 `specs/full_v1/voice/transfer_followup.md`，VoiceService.request_transfer 無值班及 apply_transfer_result 失敗時保留原案與單一待辦，無授權僅限原通話，只有確認接通才能移交。FV1-VOICE 仍負責正式訂位、渠道身分與實機驗收。

## 父卡接續

1. #88 已合入 dev，合併版本為 `d43d912148b2b4ea0175730555ee529de8f5d48a`。請 Supervisor 透過 FV1-VOICE-DEV-3 原流程接回 #79，保留 `d4ddb18d` 與六檔範圍。由原 owner 同步含此版本的最新 dev，核對 base、head 與實測合併樹。若需更新分支，普通合併並推送，新 SHA 重跑 CI 並交 Antigravity2 獨審。重跑舊 run 不會更新基線。
2. 父卡核對 validate、db-migration-lifecycle、db-repository-tests，含下列完整演練。依 `specs/full_v1/voice/transfer_followup.md` 重跑 `tests/full_v1/voice`、`tests/voice_validation_test.py`、`tests/db/full_v1_voice` 與 `tests/db/test_voice_multimedia.py`。確認無值班與失敗保留原案、無授權不外呼、並發重播僅一工作一事件、跨租戶拒絕、接通後拒絕晚到失敗。保留原正式驗收。
3. 若仍失敗，以新 run、步驟與錯誤定位。演練資料問題回報 FV1-RECOVERY-DEV-3，語音回歸由父卡修復。兩張 PR 各自取得同版證據。

## 核對紀錄

| 驗收項 | 依據與結果 | 重查方式與限制 |
| --- | --- | --- |
| 定位舊契約 | dev `a47b43d` 與 #79 合併樹 `797e5fca`。scripts/full_v1_recovery.py:993 多傳 session_id、unit_price_minor_units、currency、currency_scale_ref，缺 product_id。services/fulfillment/service.py:95 的 FulfillmentService.accept_order 從 catalog.quote 取價。 | [#79 DB](https://github.com/ajoe734/travel-ai-platform/actions/runs/50081471690/job/154403105832) 220 通過、1 失敗，test_full_backup_restore_and_restart_reconciliation_rehearsal 在 seed_synthetic_operations 中止。 |
| 修復歸屬與範圍 | #88 `80f10a33f42ef90339998319285b0a4f2c883b7a` 的 _accept_booking 傳 product_id，來源及重啟共用租戶 catalog，發布補 StoreSession、來源同意與提案批准。 | [#88 PR CI](https://github.com/ajoe734/travel-ai-platform/actions/runs/50086792951/job/154421955176) DB 216 通過。此結果僅涵蓋 #88。 |
| 父卡接回 | `git merge-tree --write-tree 80f10a3 d4ddb18` 退出 0，樹 `10b59647`。以 python3 ast 讀取兩樹唯一 accept_order 呼叫的 keywords，比對正式方法 kwonlyargs，舊樹差異如首列，新樹完全一致，退出 0。 | 僅靜態核對。未在 VM 執行合併樹 PG、實機、供應商或部署。 |
| 文件交付 | `python3 scripts/validate_repository.py`、`git diff --cached --check` 退出 0。 | 本卡只交決策文件。提交、遠端分支、PR 與父卡接續要求見本卡 ai-status.sh 交接，父卡狀態由 Supervisor 更新。 |

## #90 退修與重驗（2026-12-17）

| 驗收項 | 舊候選與修正邊界 | 重驗依據 |
| --- | --- | --- |
| 共用演練失敗 | `bc1784f4e75a44612a7e21c7ef6feeb67f4cf55a` 的 [PR DB](https://github.com/ajoe734/travel-ai-platform/actions/runs/50087286108/job/154423721601) 退出 1，215 通過。seed_synthetic_operations 發生 TypeError，後九步略過。 | 普通合併 `bafaba0e`，`git merge-base --is-ancestor d43d912 HEAD` 退出 0。#88 三檔與 `80f10a3` 一致，本卡只改決策。 |
| 報價與父卡相容性 | 合併後 `python -m pytest -q tests/full_v1/ops/test_recovery_quote_contract.py` 退出 0，7 通過，涵蓋來源失效拒單。 | `git merge-tree --write-tree d43d912 d4ddb18d` 退出 0，樹 `10b596475faa2b33706371415d5408dc43e42c83`。僅證明可合併。 |
| 完整 PostgreSQL 演練 | [#90 同版檢查](https://github.com/ajoe734/travel-ai-platform/pull/90/checks) 的 `pytest tests/db -v` 須明列 `tests/db/full_v1_recovery/test_restore_rehearsal.py::test_full_backup_restore_and_restart_reconciliation_rehearsal` PASSED。 | 該案例斷言 12 步全通過、零略過，含合成接單、pg_dump／pg_restore、跨程序報價快照、重啟先查核 UNKNOWN、PENDING 分離及兩輪重播。實際 run 與 SHA 見本卡 handoff。供應商為模擬，未代驗 #79。 |
