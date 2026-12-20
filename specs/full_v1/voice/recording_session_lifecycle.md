# FV1-VOICE-DEV-16 會話終止後禁止啟動新錄音

從 dev `750920a09b1f53b4dda6c65644748eb7462232ef`（含 `3c3d966`）接續。合併後由 FV1-VOICE 接回[錄音控制](recording_policy.md)驗收。原卡與其候選維持不變。

## 錄音命令

依 migration `0006_voice_multimedia_handoff.up.sql` 的五種會話狀態，`db/repository/voice_repository.py` 的 `set_recording_status` 在原 tenant、session 的同一筆 `SELECT … FOR UPDATE` 讀取錄音狀態、政策及會話狀態。只有從 NOTICE_GIVEN 要求 RECORDING 時，才要求政策明確允許且會話符合下列條件。

- CONNECTING 保留 `tests/db/test_voice_multimedia.py` 補告知後錄音的正例。ACTIVE 及已請求轉接的 TRANSFERRING 也可啟動。建立會話的錄音初態仍限 NOT_REQUESTED 或 NOTICE_GIVEN。
- CLOSED、DISCONNECTED 無法啟動。取得列鎖時若斷線已提交，必須先經既有續接驗證恢復有效通話，才能重新要求啟動。關閉或斷線不改寫既有錄音紀錄，仍可從 RECORDING 遮蔽為 REDACTED。
- `services/voice/service.py` 的 `VoiceService` 仍將不可見會話映射為 VoiceSessionNotFound，非法狀態與政策拒絕映射為 VoiceStateConflict。DECLINED、REDACTED 維持終態。

## 重現與驗證

A 為上述 dev 加入初版重現測試的 `3e1e69b3ef43319a8c2d5753fda5618ba63df791`。B 為修正與[完整測試](../../../tests/db/full_v1_voice/test_recording_session_lifecycle.py) `343f387ab906a8a561563b8c1c2be62146a0a5f3`。後續只補本文，交審 SHA 以 handoff 為準。隔離 PostgreSQL 16.2 使用私有 Unix socket、正式 migration 0001–0014、app_role 與合成 WEBRTC 資料。

| 驗收項 | 正式路徑與觀察 | 舊版與修正結果 |
| --- | --- | --- |
| 關閉或斷線後啟動 | test_no_recording_after_termination 以 recording=true、已告知的 ACTIVE 通話分別執行 close_session、disconnect_session 並提交 | A 兩例均未拋錯，交易內讀回 RECORDING。B 兩例均拒絕，保留 NOTICE_GIVEN 及原會話狀態 |
| 等待中的啟動 | test_waiter_rechecks_session_after_commit 以 pg_blocking_pids 確認第二條連線正等待第一條，再提交終止命令 | 基線兩例均放行。B 兩例均拋 VoiceStateConflict，第二條連線重讀確認未變 |
| 合法錄音與遮蔽 | test_recording_before_termination、test_redaction_after_termination 經 create_session、start_session、request_transfer 或終止命令 | 基線與 B 均通過三種啟動與兩種事後遮蔽 |
| 政策、拒絕終態、租戶及續接 | test_recording_policy、test_session_activation、test_resume_playback_fence、重撥及轉接回歸 | B 下列專項及語音回歸通過，無略過 |

1. `python -m pytest -q tests/db/full_v1_voice/test_recording_session_lifecycle.py --tb=short` 在 A 退出 1，2 敗。將 B 測試複製至基線完整 git archive 重跑，退出 1，4 敗、5 過。首次局部匯出缺 connectors，收集退出 2，已用完整匯出排除。
2. B 執行 `python -m pytest -q tests/db/full_v1_voice/test_recording_session_lifecycle.py tests/db/full_v1_voice/test_recording_policy.py --tb=short -rs` 退出 0，22 過，包含在下一項。
3. B 執行 `python -m pytest -q tests/db/full_v1_voice tests/db/test_voice_multimedia.py --tb=short -rs` 退出 0，122 過、7 個 jsonschema 棄用警告。
4. B 執行 `python -m pytest -q tests/full_v1/voice -rs` 退出 0，56 過。政策單元測試模擬資料庫回傳，鎖與租戶隔離由上述 PostgreSQL 測試驗證。

以上行為測試均 0 略過。Antigravity2 同版獨審、CI 與合併由候選流程追蹤。未執行真實音訊擷取、渠道接通、供應商操作及部署。

候選文件檢查 `python3 scripts/validate_repository.py` 退出 0，核對 12 份原檔、731 個本機文件連結及 5 份 JavaScript。
