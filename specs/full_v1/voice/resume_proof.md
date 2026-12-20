# FV1-VOICE-DEV-19 語音續接證明

基線為 dev 的 `4683126475fefa114519662201d1a27ad571955c`。本修訂接回
FV1-VOICE 的 SA FR-11 斷線續接，沿用[會話啟用](session_activation.md)、
[轉接識別](transfer_resume_identity.md)與[播放取消](resume_playback_fence.md)。
合成 WEBRTC 測試沒有撥打電話。母卡仍需驗收身分、原結果、聯絡授權及跨渠道整合。

## 契約與呼叫端

`services/voice/service.py` 的 VoiceService.issue_resume_challenge 與 resume_session
分別呼叫 `db/repository/voice_repository.py` 的 create_resume_challenge 與
resume_with_challenge。兩者共用 _resume_proof_hash，僅接受非空且包含非空白字元的
字串。沿用原始 UTF-8 位元組的 SHA-256，不修剪、不正規化。簽發時 repository 在
INSERT 前拋出 InvalidResumeProof，服務轉為 ResumeChallengeRejected，例外不含證明。

[0006 migration](../../../db/migrations/0006_voice_multimedia_handoff.up.sql) 的
proof_hash 僅檢查 64 位小寫十六進位，無法從摘要識別所有空白輸入。無需搬移歷史資料。
續接仍在 tenant 交易中鎖定會話、案件及符合條件的挑戰。無效輸入即使與舊摘要對應，
也走錯誤分支並回傳 None。限未過期挑戰計次，第五次鎖定。到期與成功消耗保留
clock_timestamp() 判定，成功才取消排隊音訊。

以 git grep 搜尋上述四個入口及 voice_resume_challenge 的寫入點，正式路徑只有上述兩檔。
既有測試呼叫端位於 tests/db/test_voice_multimedia.py 及 tests/db/full_v1_voice 下的
test_session_activation、test_resume_pending_query、test_resume_playback_fence、
test_transfer_resume_identity、test_voice_event_ordering。簽名不變，原呼叫端可沿用。

## 驗證紀錄

A 為只加資料庫案例的 `2be6c1b9e9832c181b447db3be6cd5a5ca56975e`。
B 為修正版 `1f3b6cdc4522ceffacb2bfee317cf5b572288d48`。
[純邏輯測試](../../../tests/full_v1/voice/test_resume_proof.py) 只替代 SQL 連線。
[資料庫測試](../../../tests/db/full_v1_voice/test_resume_proof.py) 使用正式 migration，
僅歷史摘要以 SQL 建立，競爭案例透過 pg_blocking_pids 確認第二條連線等鎖。

| 驗收項 | 入口與測試 | A → B | 證據及限制 |
| --- | --- | --- | --- |
| 直接簽發 | create_resume_challenge，test_invalid_proof_never_reaches_sql、test_digest_preserves_original_utf8 | 無效值進 SQL 或拋 AttributeError → 寫入前受控拒絕，合法摘要不變 | 下列本機純邏輯，未連 PG |
| 正式簽發 | issue_resume_challenge，test_reject_issue | 空字串及全空白可簽發，三類非字串拋 AttributeError → 五例均拒絕且查無挑戰 | A、B PostgreSQL |
| 歷史挑戰 | resume_session，test_legacy_blank | 兩種空白摘要都可恢復 → 每次拒絕後仍斷線、零消耗、音訊仍排隊，第五次鎖定且禁止再簽 | A、B PostgreSQL |
| 精確比對與並發 | resume_with_challenge，test_exact_proof_race | 兩版均拒絕修剪值，原值並發僅一次成功，重新斷線不能重播。保留原轉接，取消舊排隊音訊 | A、B PostgreSQL |
| 到期、隔離與回滾 | test_session_activation、test_resume_playback_fence、test_transfer_resume_identity | 兩版均通過 | A、B PostgreSQL，未操作供應商 |

在 A 的產品碼套用 B 的純邏輯測試，執行 `python -m pytest tests/full_v1/voice/test_resume_proof.py -q --tb=no`
退出 1，1 通過、8 失敗、0 略過。B 同檔退出 0，9 通過、0 略過。
B 執行 `python -m pytest tests/full_v1/voice tests/voice_validation_test.py -q`
退出 0，84 通過、0 略過。本機 `python -m pytest tests/db/full_v1_voice tests/db/test_voice_multimedia.py -q`
退出 0，未設定 DSN，0 實跑、134 略過。

Hosted PostgreSQL 16 執行 `pytest tests/db -v`。
[A 逐例結果](https://github.com/ajoe734/travel-ai-platform/actions/runs/50220390691/job/154886253550)
退出 1，726 通過、7 失敗、0 略過，失敗全為上述簽發與歷史挑戰案例。
[B 逐例結果](https://github.com/ajoe734/travel-ai-platform/actions/runs/50220478333/job/154886534212)
退出 0，733 通過、0 失敗、0 略過，含新增 8 例。兩版各有 9 項警告。
B 的 validate、db-migration-lifecycle 皆通過。B 後只補本文，最終候選同版 CI、
Antigravity2 獨審與合併以 FV1-VOICE-DEV-19 的 PR 與候選紀錄為準。
