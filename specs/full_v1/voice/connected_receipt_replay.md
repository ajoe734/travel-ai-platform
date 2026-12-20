# FV1-VOICE-DEV-9 真人接通回執重播 v1

基線為 dev `1af886378a5995c20d4e7c4deed52f84163f4bc5`。沿用[轉接失敗接續及操作權 v2](transfer_followup.md)，收緊 CONNECTED 同終態重播。母卡 FV1-VOICE 從 [VoiceService.request_transfer 與 apply_transfer_result](../../../services/voice/service.py) 接回真實渠道與訂位驗收。本卡僅用合成通話及案件，未外呼、建立訂單或部署。

## 回執判定

[0006 migration](../../../db/migrations/0006_voice_multimedia_handoff.up.sql) 的 voice_transfer.provider_result_ref 為可空 text。省略參數等於 None，僅與 None 相符。空字串是文字值，保留大小寫與空白。REQUESTED → RINGING → CONNECTED 以接通回執取代響鈴參照，即使接通未提供回執也不沿用響鈴值。FAILED 仍可從 REQUESTED 或 RINGING 進入。

[set_transfer_status](../../../db/repository/voice_repository.py) 在同租戶交易依序鎖住 transfer、session、Case，按已提交的終態和回執判定。相同終態且回執相同才回傳原結果及 changed=False。不同回執由服務回報 VoiceStateConflict（VOICE_STATE_CONFLICT），接通訊息為 `conflicting transfer connection receipt`，失敗沿用 `conflicting transfer failure receipt`。相反終態仍拒絕。舊資料不回填。

唯一正式呼叫端 _transfer_result 在 changed=False 時直接回傳 status 與 provider_result_ref。首次接通關閉通話，僅在權屬版本仍相同時移交一次，並保存一次 VoiceTransferConnected。人工先接手時事件記錄 SKIPPED_OWNER_CHANGED。後續重播不重判權屬、不補事件。首次失敗依儲存的回執建立跟催，含無值班的空回執。

## 修復與驗證

[回歸檔](../../../tests/db/full_v1_voice/test_connected_receipt_replay.py) 使用正式 migration、app_role、租戶交易及 PostgreSQL 16。雙連線案例以 pg_blocking_pids 確認第二筆交易等待首筆提交。以下 hosted 工作均執行 `pytest tests/db -v`。

- [重現 694a781a906b0a7bb2a613d7b2ac8646770ed1cd](https://github.com/ajoe734/travel-ai-platform/actions/runs/50146605527/job/154632819767) 僅新增最小案例。A 接通後重播 B 未拋 VoiceStateConflict，目標 0/1 通過，全組 376/377 通過、1 失敗、0 略過，退出 1。
- 修正與完整測試版 `6653ffe021433a580847bc08dc0caa58ae824537` 本機執行 `python -m pytest -q tests/full_v1/voice tests/voice_validation_test.py`，59/59 通過、0 失敗、0 略過，退出 0。
- [同一修正版的隔離資料庫工作](https://github.com/ajoe734/travel-ai-platform/actions/runs/50146889689/job/154633821817) 退出 0，目標 10/10、全組 386/386 通過，均 0 失敗、0 略過，全組 9 個警告。下表各列沿用此命令、版本及證據。其後只補本文件，最終 SHA、獨審及 CI 由候選紀錄追蹤。

| 驗收與觸發情境 | 修改位置及案例 | 舊版 → 修正版 | 限制 |
| --- | --- | --- | --- |
| 相同回執只接手及發事件一次，異值不得改寫，跨租戶拒絕 | set_transfer_status、_transfer_result、test_conflicting_connected_receipt | A/B 舊版誤收 → 4/4 通過，含 None 雙向及空字串，核對原回執、權屬、CLOSED 與唯一事件 | 舊版只跑 A/B |
| 並發同值及異值 | set_transfer_status、test_competing_receipts | 新增 4/4 通過，CONNECTED 保留首筆與一次移交，FAILED 保留 ACTIVE、原案及一筆跟催事件 | 兩條連線，未連渠道 |
| 人工接手競爭與後續重播 | _transfer_result、test_competing_takeover | 新增 2/2 通過，兩種鎖順序均保留人工、正確版本及首次事件判定 | 合成人工身分 |
