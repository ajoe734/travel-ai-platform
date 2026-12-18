# FV1-VOICE-DEV-14 斷線續接的轉接識別 v1

基線為 dev `ca3bce4ea3d67e988eb32c6c2d36989e75db33f4`，含指定的
`47e631e647af6c4a5e6377f92b1dfddec4b95362`。本修訂更新[續接狀態](session_activation.md)
與[回執判定](connected_receipt_replay.md)，保留[真人權屬條件](redial_transfer_ownership.md)。
原卡 FV1-VOICE 從 [VoiceService](../../../services/voice/service.py) 的 resume_session、
request_transfer 和 apply_transfer_result 接回渠道查核及外部驗收，不改原卡候選。

## 判定與鎖

[正式 schema](../../../db/migrations/0006_voice_multimedia_handoff.up.sql) 以 tenant_id、id
識別轉接，以同租戶 session_id 關聯會話。[repository](../../../db/repository/voice_repository.py)
的 _pending_transfer_id 在會話和案件鎖內查 REQUESTED、RINGING，最多讀兩筆。
不依建立時間挑選，也不反向鎖住其他轉接。回執仍依序鎖轉接、會話、案件，
續接依序鎖會話、案件、challenge。所有正式寫入均以會話鎖序列化。
無值班只處理同交易剛新增的轉接。

- resume_with_challenge 驗證成功後，零筆回 ACTIVE，唯一未決則回 TRANSFERRING。
  保留原識別及響鈴參照，渠道沿原操作查核。斷線期間仍拒絕推進回執。
- create_transfer_from_active 在 ACTIVE 且具 AI 權屬時仍須確認零筆未決。
  服務拒絕新請求時回 TransferDestinationRejected，不觸發無值班跟催。
- set_transfer_status 僅讓唯一未決且識別符合的操作依既有狀態機推進。
  同終態同參照重播先回原結果，_transfer_result 不重做副作用。異值或相反終態拒絕。
  FAILED 才恢復 ACTIVE 並建立原操作待辦，CONNECTED 關閉且沿用權屬版本及持有人檢查。
- 歷史多筆未決時拒絕推進及續接，回 VoiceStateConflict，保留 challenge 和各筆資料。
  須由原渠道查明各操作結果，本卡不自動裁決、不補發、不回填。

## 驗收紀錄

[回歸案例](../../../tests/db/full_v1_voice/test_transfer_resume_identity.py) 使用合成 WEBRTC、
正式 migration 0001–0014、私有 Unix socket 的 PostgreSQL 16.2 及 app_role。
只有歷史重疊案例直接準備舊資料。競態以兩條連線及 pg_blocking_pids 確認等待。

| 觸發與位置 | 舊版實測（1） | 修正版實測（2、4） |
| --- | --- | --- |
| test_resume_identity，challenge 後請求 B，再送 A CONNECTED | A 響鈴、B REQUESTED，會話 TRANSFERRING → CLOSED，AI 版本 0 → 真人 transfer:A 版本 1，新增 VoiceTransferConnected，無 Work，B 未動 | B 拒絕，A 保留 ring，真實輸入接通結果後僅移交一次 |
| 同路徑 A FAILED | B 仍 REQUESTED，會話變 ACTIVE，AI 版本 0 未動，新增 RUNNING Work 及 VoiceTransferFollowupRequested，無接通事件 | A 確認失敗後才可請求 B，B 響鈴時重播 A 或送衝突回執均不改狀態，B 可正常接通 |
| test_legacy_overlap、test_requested_resume | 舊版未另跑 | 舊 ACTIVE 未決擋新請求，雙筆未決拒兩種結果且不消耗挑戰，單筆 REQUESTED 可續接及響鈴 |
| test_resume_races_receipt、test_failure_races_new_request | 舊版未另跑 | 續接後可處理兩種回執，失敗先提交才接受 B，反序拒 B |
| test_tenant_and_no_duty、既有真人接手競態 | 舊版未另跑 | 跨租戶不可見，無值班只為合法新轉接產生 NO_ON_DUTY，既有真人保護回歸通過 |

1. 僅新增重現案例的 `4f5e0e13b46d950e40275aa7e4d3260fdf7bf4d9` 執行
   `python -m pytest -q tests/db/full_v1_voice/test_transfer_resume_identity.py --tb=short`，
   退出 1，2 敗。相同案例在 `9ff8d4b733cdf41bdd889d14da67006b18ab4034` 退出 0，2 過。
2. 擴充測試版 `9a07d2265592b40305796aa91f5b363d85b22586` 執行上述命令加 `-rs`，10 過。
3. 同版 `python -m pytest -q tests/full_v1/voice tests/voice_validation_test.py --tb=short -rs`，59 過。
4. 同版 `python -m pytest -q tests/db/full_v1_voice tests/db/test_voice_multimedia.py --tb=short -rs`，
   106 過（含第 2 組），7 則既有 jsonschema 棄用警告。
5. 同版 `python3 scripts/validate_repository.py` 通過。第 2 至 5 項退出 0，各測試組均 0 略過。

後續僅補本文件。最終候選的 hosted CI 與 Antigravity2 獨審由候選流程記錄。
未外呼、未操作真實交易、未部署。
