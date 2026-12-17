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
| 真人同版發起 | create_transfer_from_active，test_same_revision_request | 舊版未拒絕，修正後拒絕且轉接及接通事件均為 0 | 1、2 | 舊播放測試已修正，見下 |
| 在途同版接通 | set_transfer_status、_transfer_result，test_legacy_connected | 舊版覆寫 desk-agent 並從 1 增至 2，修正後保留真人及版本 1，重播僅 1 筆跳過移交事件 | 1、2 | 合成回執 |
| 交還及隔離 | test_handback_requires_fresh_session | 舊會話與異租戶被拒，新會話移交一次，重播仍為 1 筆事件 | 2 | 合成回執 |
| 兩種提交順序 | [test_connected_order](../../../tests/db/full_v1_voice/test_transfer_ownership_race.py) | 真人先提交僅加 1，接通先提交再人工接手共加 2，重播均保留真人及唯一原事件 | 2、3 | 本輪完整回歸見下 |

1. `python -m pytest -q tests/db/full_v1_voice/test_redial_transfer_ownership.py tests/db/full_v1_voice/test_transfer_ownership_race.py::test_stale_request --tb=short -rs`。
   反例版 `50275f4970a9069ff3ee73498b5d507a95f70868` 退出 1，2 敗，過期版本對照 1 過。
   修正版 `665721d4e44f37d0789b09e451bf2d3be57619b5` 退出 0，3 過。
2. 擴充測試版 `c8aa4b98646e65aa78828256876ef637c961dfbd` 執行
   `python -m pytest -q tests/db/full_v1_voice/test_{redial_transfer_ownership,transfer_ownership_race,transfer_followup,connected_receipt_replay,playback_start_guard}.py --tb=short -rs`，退出 0，30 過。
3. 同版 `python -m pytest -q tests/db/full_v1_voice tests/db/test_voice_multimedia.py --tb=short -rs`，
   退出 1，95 過、1 敗、7 則既有 jsonschema 棄用警告。
   [test_redial_transfer_and_tenant_boundary](../../../tests/db/full_v1_voice/test_redial_human_ownership.py#L129)
   要求同版真人持有時成功發起並覆寫真人，實際收到 TransferDestinationRejected。
   該檔當時超出本卡 write_scopes，本輪已納入。
4. 同版 `python -m pytest -q tests/full_v1/voice tests/voice_validation_test.py --tb=short -rs`
   退出 0，59 過。以上各組均 0 略過，重疊範圍不累加。

未接真實電信、部署或代驗母卡。由 Antigravity2 同版獨審，候選 CI 另依 GitHub 紀錄。

`python3 scripts/validate_repository.py` 於擴充測試版及補入本文件後皆退出 0。
GitHub 亦以 `pytest tests/db -v` 重現，[反例版](https://github.com/ajoe734/travel-ai-platform/actions/runs/50173174046)
541 過、2 敗，[修正版](https://github.com/ajoe734/travel-ai-platform/actions/runs/50173224436)
542 過、1 敗，僅餘上述舊斷言，兩次皆退出 1、0 略過。

## 同版真人重撥的舊斷言修正

[CI 50173581204](https://github.com/ajoe734/travel-ai-platform/actions/runs/50173581204)
在 `33c8f42f901c8ee0e4a3a4c91abb6f8e0a6c2cdd` 的 db-repository-tests
為 543 過、1 敗、0 略過。合併 dev `05d577c9006185de3a4bc1ef5712538b3de87e81`
後，在 `93232ec5391d9cdac7572e3e9ea0032c7347cc33` 以雙連線重現唯一失敗。
第二條連線已提交 HUMAN_MERCHANT/desk，重撥會話的版本與案件相同。
即使目的地也叫 desk，舊斷言要求改成 transfer 識別碼，會覆寫真人。

本輪只修正 [test_redial_transfer_and_tenant_boundary](../../../tests/db/full_v1_voice/test_redial_human_ownership.py#L120)
與本文件。沿用正式權屬判定，異租戶的播放、查詢及轉接均回報 VoiceSessionNotFound。
本租戶收到 TransferDestinationRejected，另開交易確認會話仍為 ACTIVE、真人及版本未變，
且沒有轉接、播放或查詢事件。下表修正版為 `2bc1c4e87a40e4d960c73623433a7390c0dd7f9b`。
各組範圍重疊，均為 0 略過。語音 PostgreSQL 包含上表四項、在途接通及正常移交的重播。

| 檢查命令 | 結果 |
| --- | --- |
| `python -m pytest -q tests/db/full_v1_voice/test_redial_human_ownership.py::test_redial_transfer_and_tenant_boundary --tb=short -rs` | 同步後原例 1 敗，退出 1。修正後 1 過，退出 0 |
| `python -m pytest -q tests/db/full_v1_voice tests/db/test_voice_multimedia.py --tb=short -rs` | 96 過，退出 0 |
| `python -m pytest -q tests/full_v1/voice tests/voice_validation_test.py --tb=short -rs` | 59 過，退出 0 |
| `python -m pytest -q tests/db --tb=short -rs` | Unix socket 首輪 553 過、11 個環境設定錯誤，退出 1。改用隔離的 127.0.0.1 PostgreSQL 16.2 後全量 564 過，退出 0 |
| `python -m pytest -q tests --ignore=tests/db --tb=short -rs` | 1681 過，另 172 個子測試通過，退出 0 |
| `python3 scripts/validate_repository.py` | 通過，退出 0 |

開發啟動及還原演練的 fixture 限定本機 TCP，重跑未修改測試限制。
本機 pytest 9.2.0、psycopg 3.3.10、jsonschema 4.26.0，CI 另以 db/requirements.txt 固定版本重驗。
