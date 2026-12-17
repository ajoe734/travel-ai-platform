# FV1-VOICE-DEV-13 重撥轉接權屬 v1

指定基線 `bf0d01a08e08e459664761f87a1c0bf4da00ba27` 快轉至 dev
`1227d94190b71b02afbc20727f59ba91e80b921d`。本修訂延伸[真人接手後重撥](redial_human_ownership.md)，
更新[接通回執](connected_receipt_replay.md)中僅核對版本的移交條件。合併後由 FV1-VOICE
從 [VoiceService.request_transfer 與 apply_transfer_result](../../../services/voice/service.py)
接回渠道及外部驗收。母卡與其候選維持原狀。

## 判定與證據

重撥時 create_session 會保存真人接手後的版本。即使版本相同，仍須查驗
[case_record.current_owner](../../../db/migrations/0001_tenancy_and_core_case.up.sql)。
[voice_repository](../../../db/repository/voice_repository.py) 在租戶交易內以
lock_session_and_case 依序鎖住會話及案件。_can_transfer_case 同時要求版本相同及
ai_owns_case 通過，沿用播放的 AI_AGENT 與標準 UUID 規則。

- create_transfer_from_active 僅允許符合兩項條件的 ACTIVE 會話。拒絕時服務回報
  TransferDestinationRejected，維持 ACTIVE，不新增轉接。交還 AI 後須使用新會話。
- set_transfer_status 先鎖 [voice_transfer](../../../db/migrations/0006_voice_multimedia_handoff.up.sql)。
  首次 CONNECTED 保存回執、關閉會話，並傳回鎖內判定。_transfer_result 在同一交易
  依判定移交一次或保留現任持有人。VoiceTransferConnected v1 沿用移交前的版本，
  TRANSFERRED 表示移交，SKIPPED_OWNER_CHANGED 也涵蓋同版但已由真人持有的情況。
  相同回執重播直接回傳，不新增事件。衝突回執與[失敗待辦](transfer_followup.md)沿用舊契約。

## 修復與驗證

使用私有 Unix socket 的 PostgreSQL 16.2、正式 migration 0001 至 0014、app_role 及合成 WEBRTC。
[重撥案例](../../../tests/db/full_v1_voice/test_redial_transfer_ownership.py)以另一連線提交真人接手。
在途案例只以 SQL 準備舊版 REQUESTED 與 TRANSFERRING，響鈴、接通及重播皆走正式服務。

| 驗收情境 | 原始碼與案例 | 舊版及修正版結果 | 命令 | 待驗 |
| --- | --- | --- | --- | --- |
| 真人同版發起 | create_transfer_from_active，test_same_revision_request | 舊版未拒絕，修正後拒絕且轉接及接通事件均為 0 | 1、2 | 舊播放測試衝突見下 |
| 在途同版接通 | set_transfer_status、_transfer_result，test_legacy_connected | 舊版覆寫 desk-agent 並從 1 增至 2，修正後保留真人及版本 1，重播僅 1 筆跳過移交事件 | 1、2 | 合成回執 |
| 交還及隔離 | test_handback_requires_fresh_session | 舊會話與異租戶被拒，新會話移交一次，重播仍為 1 筆事件 | 2 | 合成回執 |
| 兩種提交順序 | [test_connected_order](../../../tests/db/full_v1_voice/test_transfer_ownership_race.py) | 真人先提交僅加 1，接通先提交再人工接手共加 2，重播均保留真人及唯一原事件 | 2、3 | 完整回歸尚有 1 敗 |

1. `python -m pytest -q tests/db/full_v1_voice/test_redial_transfer_ownership.py tests/db/full_v1_voice/test_transfer_ownership_race.py::test_stale_request --tb=short -rs`。
   反例版 `50275f4970a9069ff3ee73498b5d507a95f70868` 退出 1，2 敗，過期版本對照 1 過。
   修正版 `665721d4e44f37d0789b09e451bf2d3be57619b5` 退出 0，3 過。
2. 擴充測試版 `c8aa4b98646e65aa78828256876ef637c961dfbd` 執行
   `python -m pytest -q tests/db/full_v1_voice/test_{redial_transfer_ownership,transfer_ownership_race,transfer_followup,connected_receipt_replay,playback_start_guard}.py --tb=short -rs`，退出 0，30 過。
3. 同版 `python -m pytest -q tests/db/full_v1_voice tests/db/test_voice_multimedia.py --tb=short -rs`，
   退出 1，95 過、1 敗、7 則既有 jsonschema 棄用警告。
   [test_redial_transfer_and_tenant_boundary](../../../tests/db/full_v1_voice/test_redial_human_ownership.py#L129)
   要求同版真人持有時成功發起並覆寫真人，實際收到 TransferDestinationRejected。
   該檔超出本卡 write_scopes，待 Supervisor 擴充後保留異租戶及無播放斷言，改驗拒絕與原權屬。
4. 同版 `python -m pytest -q tests/full_v1/voice tests/voice_validation_test.py --tb=short -rs`
   退出 0，59 過。以上各組均 0 略過，重疊範圍不累加。

未接真實電信、部署或代驗母卡。待完整回歸通過後交 Antigravity2 同版獨審與 CI。

`python3 scripts/validate_repository.py` 於擴充測試版及補入本文件後皆退出 0。
GitHub 亦以 `pytest tests/db -v` 重現，[反例版](https://github.com/ajoe734/travel-ai-platform/actions/runs/50173174046)
541 過、2 敗，[修正版](https://github.com/ajoe734/travel-ai-platform/actions/runs/50173224436)
542 過、1 敗，僅餘上述舊斷言，兩次皆退出 1、0 略過。
