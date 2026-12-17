# FV1-VOICE-DEV-3 轉接失敗接續 v1

基線為 dev `d365840b9d5b70fa016c497f9f358cf19e091bc9`，包含 `09f37d68`、`b7a97536`。依[完整第一版無人接聽規則](../../../docs/architecture/travel-ai-operating-heart/12-first-release-complete-system.md)及 [ENG-10](../../voice/README.md) 補上待回覆工作。原卡 FV1-VOICE 從 [VoiceService](../../../services/voice/service.py) 接回值班資料、可信聯絡授權及實際渠道，保留正式訂位、渠道身分與實機驗收。

## 交易與回覆契約

- 呼叫端維持原租戶交易。已設定的目的地通過白名單後，`request_transfer` 使用本地 `on_duty(tenant_id, destination_ref)`。未注入時沿用原轉接流程。明確無值班時，原交易內即記為 FAILED／NO_ON_DUTY，供應商回執為空。回傳值僅為轉接識別，渠道只可對仍為 REQUESTED 的請求進行轉接。
- `apply_transfer_result` 收到 FAILED 時記為 TRANSFER_FAILED。鎖定 transfer、session、case，恢復 ACTIVE 並以 transfer_id 作為同租戶 Work 的主鍵。原案與回覆所有權不變。僅 RINGING → CONNECTED 可關閉通話，操作權移交依下方 v2 版本檢查。相同失敗回執重播回傳原結果，衝突回執或矛盾終態拒絕。儲存失敗會回滾該命令。既有歷史 FAILED 不自動回填。
- [接續處理](../../../services/voice/transfer_followup.py)建立 RUNNING 的 VOICE_TRANSFER_FOLLOWUP。原負責人承接，完成條件為取得回覆送達證據。首筆 VoiceTransferFollowupRequested v1 保存案件類別、需求與所有權版本、原 next_step 摘要、責任人、原因、回覆安排、案件、通話與轉接識別。透過 [get_transfer_followup](../../../db/repository/voice_repository.py) 以租戶及轉接識別讀取快照與現行工作狀態。快照不授予執行權。
- 本地 `contact_grant_lookup(tenant_id, case_id, session_id)` 只回傳可信來源確認可供本案回覆的 ContactGrant 或空值。有效且三者相符才記錄原 CALLBACK 或 MESSAGE 渠道、聯絡與授權參照及期限。其他情況僅限原通話 IN_SESSION_ONLY，斷線後等待旅客重新接續或取得新授權。未承諾回覆時間，未發送或外呼。執行前仍須核對當前負責人、政策、授權有效性及撤回狀態。

## 驗收證據

實作與測試版本 `87fd096adc223b13dd253e4cda1abd82f2356d62`，後續僅補本文件。合成通話、值班與授權資料，正式 migration 0001–0014、app_role 與 PostgreSQL 16.2 隔離 Unix socket。下列修正版命令皆退出 0，無失敗或略過。

| 情境 | 原始碼與測試 | 結果與限制 |
| --- | --- | --- |
| 無值班與失敗 | [資料庫專項](../../../tests/db/full_v1_voice/test_transfer_followup.py) 的 test_failed_retains_original_case、test_no_duty_has_no_provider_receipt | 基線套用最小案例執行 `python -m pytest -q tests/db/full_v1_voice/test_transfer_followup.py` 退出 1，ACTIVE 且 Work 為空。修正後保留原案與待辦，無虛構接通。 |
| 摘要、責任與聯絡範圍 | [授權測試](../../../tests/full_v1/voice/test_transfer_followup.py)、資料庫專項的 no_duty、failed_lookup | `python -m pytest -q tests/full_v1/voice tests/voice_validation_test.py` 42 通過。資料庫另驗證無授權無 outbox、查詢錯誤回滾、響鈴參照未冒充失敗回執。 |
| 並發重播、晚到失敗 | voice_repository.set_transfer_status、資料庫專項的 concurrent_replay、connected | 兩連線並發再重播，只有一工作一事件。接通後失敗遭拒。`python -m pytest -q tests/db/test_voice_multimedia.py` 6 通過。 |
| 重連、租戶隔離、插話與同意 | get_transfer_followup、[事件排序](event_ordering.md)、[同意](consent.md) | `python -m pytest -q tests/db/full_v1_voice` 17 通過，含新連線及跨租戶拒絕。另於 `371d862` 執行 `pg_ctl restart`，以 app_role 逐租戶重讀 5 筆合成事件，核對 transfer_id、session_id 與 get_case，退出 0。其後僅加回滾測試及文件。 |

`python3 scripts/validate_repository.py` 為靜態檢查。全庫 CI 與 Antigravity2 獨審以 handoff 候選為準。未連真實供應商、執行外部聯絡或部署。

## #79 還原演練退修與重驗

[舊候選 d4ddb18 的 DB 檢查](https://github.com/ajoe734/travel-ai-platform/actions/runs/50081471690/job/154403105832) 退出 1，220 通過、1 失敗。還原演練的 seed_synthetic_operations 將舊參數 session_id 傳給 FulfillmentService.accept_order。依 [#90 決策](../../../support/unblock/FV1-VOICE-DEV-3/FV1-VOICE-DEV-3-UNBLOCK-PLANNING-DECISION.md) 普通合併 dev `1c1b7c3`，包含 #88 的 _accept_booking 與指定來源報價修復。合併版 `8900d26` 的樹為 `b6db1ce0`，上述語音實作及測試與舊候選一致。

- 合併版執行前述語音單元測試 42 通過，`python -m pytest -q tests/full_v1/ops/test_recovery_quote_contract.py` 7 通過，均無失敗或略過。兩項與 repository validation 均退出 0。
- 本輪 VM 未啟動資料庫。[#79 同版 CI](https://github.com/ajoe734/travel-ai-platform/pull/79/checks) 的 db-repository-tests 執行 `pytest tests/db -v`，須核對 full_v1_voice、test_voice_multimedia.py 與 test_full_backup_restore_and_restart_reconciliation_rehearsal。最終候選、run 與結果記於本卡 handoff。上表語音重啟證據沿用原實作版本，整體還原演練另驗。

## FV1-VOICE-DEV-5 轉接與案件操作權 v2

核對基準 `72fc4ea1` 的 #79、#98 與工作分支起點 `ffd07e46`，兩者語音服務及 repository 無差異。原卡 FV1-VOICE 從 `VoiceService.request_transfer`、`apply_transfer_result` 接回實際渠道，仍須驗收正式跨渠道身分與續接。此處只使用合成通話及人工接手資料。

- `create_transfer_from_active` 鎖定同租戶 session、Case 後，比對 session 的 `case_owner_revision` 與 Case 的 `owner_revision`。版本不同時拒絕建立轉接，回報 `TransferDestinationRejected`。
- `set_transfer_status` 依序鎖定 transfer、session、Case。首次接通時，`_transfer_result` 只在鎖內兩版本相等時移交。兩種順序都保存 CONNECTED、真實回執參照並關閉 session。回傳的 status 僅代表通話結果。遲到接通不建立失敗跟催。
- 同交易寫入 `outbox_event` 的 `VoiceTransferConnected` v1，依 tenant、aggregate_type=VoiceTransfer、aggregate_id=transfer_id、sequence=1 查核。payload 保存 case_id、session_id、通話建立時的 case_owner_revision 與接通判定前的 owner_revision。ownership 為 TRANSFERRED（移交一次）或 SKIPPED_OWNER_CHANGED（保留現任）。此歷史判定不授權後續操作。重播不追加事件或重做移交，歷史終態不回填。

### 重現與驗證

以 PostgreSQL 16.2 隔離 Unix socket、正式 migration 0001–0014 與 app_role 執行[雙連線案例](../../../tests/db/full_v1_voice/test_transfer_ownership_race.py)。舊版測試提交 `cee2ce4ac607b59b35df4a8a5777381021439b0f` 執行 `python -m pytest -q tests/db/full_v1_voice/test_transfer_ownership_race.py --tb=short` 退出 1，兩敗一過。修正版 `6f048c7efd867898f1afc7c3e811ab52cf9b6880` 初次合跑因同名模組收集衝突退出 2，改用 `python -m pytest --import-mode=importlib -q tests/db/full_v1_voice tests/db/test_voice_multimedia.py tests/full_v1/voice --tb=short` 退出 0，74 通過、無略過。以下皆為本機結果，正式供應商、上線與 hosted CI 未驗。

| 驗收情境 | 程式與測試依據 | 舊版 → 修正版 |
| --- | --- | --- |
| 轉接前已換人 | create_transfer_from_active、test_stale_request | 舊版未拒絕 → 保持 ACTIVE，無轉接列 |
| 響鈴後人工先接手 | _transfer_result、test_connected_order[True] | 版本誤增至 2 → 保留人工與版本 1，接通證據僅一筆 |
| 接通在先、人工在後、重播 | 同上 [False]、take_over_ownership | 舊版順序對照通過 → 首次只移交一次，重播保留後來人工與版本 2，跨租戶不可查案或讀事件 |
| 同交易保存結果 | test_connected_evidence_failure_rolls_back | 新增案例通過，模擬事件取時失敗，回滾至響鈴及原權屬後可重試 |
| 失敗跟催、無值班 | retain_followup、test_transfer_followup.py | 既有回歸通過，保留原案與失敗原因，無值班無供應商回執 |
