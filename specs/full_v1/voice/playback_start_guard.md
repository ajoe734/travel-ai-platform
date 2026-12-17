# FV1-VOICE-DEV-10 排隊後起播授權

## FV1-VOICE 接回位置

一般播放與[等待提示](query_progress.md)共用 [VoiceService.set_playback_status](../../../services/voice/service.py)。
音訊端在新的 `db.tenant_transaction` 以可信 tenant、原 playback_id 和 PLAYING 要求起播。
成功提交後才可送音訊。VoiceStateConflict 時丟棄本次播放指令，不替換版本或重新排隊。
拒絕本身不改寫播放列。QUEUED 只代表已排隊。

- [voice_repository.start_playback](../../../db/repository/voice_repository.py) 依
  [0006](../../../db/migrations/0006_voice_multimedia_handoff.up.sql) 的租戶複合鍵及會話外鍵，
  先無鎖讀取 session_id、demand_revision，再用 lock_session_and_case 依序鎖同租戶會話與其案件。
  會話須 ACTIVE，case_owner_revision 等於 owner_revision，播放版本等於案件需求版本。
  最後以 tenant、播放 ID、原會話、原版本及 QUEUED 條件更新並核對一列。所有步驟在同筆交易。
- repository 的 set_playback_status 僅收結果。PLAYING 可回報 PLAYED 或 INTERRUPTED，
  QUEUED 可取消為 INTERRUPTED。[查詢完成](../../../services/voice/query_progress.py)沿用此取消入口。
  已起播後斷線或換人仍可記錄完成。[改口](event_ordering.md)造成的 INTERRUPTED 與 PLAYED 均不可覆寫。
  本卡不新增供應商收據，不更動原卡或外部驗收。

## PostgreSQL 驗證紀錄

隔離 PostgreSQL 16.2、私有 Unix socket、正式 migration 0001–0014、app_role 與合成 WEBRTC。
基線 A 為 `7cdac3df05f674e6bfe32fb87873ea9ca6cfbac8`。修正版 B 為
`be357e4cdb8ad2210910b1dbfb958e761eff5d4c`。下表對應[正式入口測試](../../../tests/db/full_v1_voice/test_playback_start_guard.py)。

| 驗收與案例 | 依據及修改位置 | A → B 實際結果 | 命令與限制 |
| --- | --- | --- | --- |
| 排隊後斷線、關閉、轉接、接手，test_committed_change | VoiceService 分流、start_playback 檢查 ACTIVE 及權屬 | 四種均提交 PLAYING → 四種均拒絕，重讀 QUEUED | 1、2，合成通話 |
| 同案另一會話改口，test_other_session_correction | interrupt_for_correction、start_playback 比對案件版本 | 舊版起播未拒絕 → 第 1 版保留 QUEUED，第 2 版 PLAYING | 2，正式案件與兩會話 |
| 斷線、接手競爭，test_contended_start | lock_session_and_case、條件更新 | 兩種均未等待 → pg_blocking_pids 確認等待，前筆可 NOWAIT 鎖播放，提交後晚到起播被拒 | 2，兩條 app_role 連線 |
| 租戶、重複與終態，test_result_scope_and_terminal_states | repository 結果入口移除 PLAYING 目標 | 舊入口可直接起播 → 拒絕旁路與跨租戶，已播後斷線接手仍可回報 PLAYED，兩種終態均保留 | 2，未連電信商 |
| 事件排序、等待、轉接及續接 | test_voice_event_ordering、test_query_progress、test_transfer_followup、test_transfer_ownership_race、test_session_activation | B 全過 | 3，A 未跑整組 |

1. `python -m pytest -q tests/db/full_v1_voice/test_playback_start_guard.py --tb=short`。
   A 加入初版測試（保存於 `75dcb0056503334285d72d91af4c36eb408f7390`）退出 1，4 敗。
   `fa24080406b82bcd7719ff0c537f7c46f8ddd988` 退出 0，4 過。
2. 同命令，將 B 的完整測試複製到 A 的 git archive，退出 1，8 敗。B 退出 0，8 過。
3. `python -m pytest --import-mode=importlib -q tests/db/full_v1_voice tests/db/test_voice_multimedia.py tests/full_v1/voice --tb=short -rs`
   退出 0，131 過，7 個 jsonschema 棄用警告。以上均 0 略過。

候選僅再加本文件。完整 SHA 與 PR 以 handoff 為準。全庫 CI、Antigravity2 同版獨審與合併待流程收錄。
未執行真實電話、對外交易或部署。合併後由 FV1-VOICE 接回音訊端及外部驗收。
