# FV1-VOICE-DEV-15 續接時取消舊佇列

## FV1-VOICE 接回位置

沿用[起播契約](playback_start_guard.md)、[查詢完成](query_progress.md)及
[轉接續接](transfer_resume_identity.md)。[VoiceService.resume_session](../../../services/voice/service.py)
成功後，音訊端丟棄本通話舊排程。若延遲指令仍到達，必須以原 playback_id 經
set_playback_status 要求 PLAYING，交易提交後才可播音。收到 VoiceStateConflict 即丟棄。
新的有效播報由 create_playback 或新查詢的 WAITING 排隊。不可重排同一等待提示。

[resume_with_challenge](../../../db/repository/voice_repository.py) 沿用 lock_session_and_case
的會話、案件鎖序，驗證挑戰與未決轉接，消耗挑戰並恢復 ACTIVE 或 TRANSFERRING 後，
同交易依 tenant_id、session_id 把所有 QUEUED 轉為 INTERRUPTED。
[0006](../../../db/migrations/0006_voice_multimedia_handoff.up.sql) 已有這些狀態、複合鍵與 RLS。
不改需求、權屬、API 或資料表。排隊與 start_playback 共用會話及案件鎖，晚到起播等鎖後
仍須符合 QUEUED。斷線或驗證失敗本身不取消。已起播可照常回報結果。

[apply_progress](../../../services/voice/query_progress.py) 原本已檢查提示狀態。
現在只鎖同租戶、會話、需求版本與播放 ID 下仍為 QUEUED 或 PLAYING 的列，
沿用 set_playback_status 取消。已中斷或播畢只收尾查詢，重送沿用 outbox 去重。

## 驗收證據

基線 dev `8cc62f541d64dc2f6db4b817aa5ff5bc1e1ee9b6`。
[正式入口案例](../../../tests/db/full_v1_voice/test_resume_playback_fence.py) 使用合成 WEBRTC、
可控查詢時鐘、隔離 PostgreSQL 16.2 私有 Unix socket、正式 migration 0001–0014 與 app_role。

| 情境 | 入口與舊版實測 | 修正版實測 | 命令 |
| --- | --- | --- | --- |
| test_delayed_start | 斷線時拒絕且仍 QUEUED。驗證後兩版本不變，原 ID 起播未拒絕，跨交易重讀 PLAYING | 拒絕且重讀 INTERRUPTED，新 ID 可起播 | 1 |
| test_wait_completion | query_progress，舊版未另跑 | 同通話一般與提示佇列均失效，新提示可播。完成仍可中斷 PLAYING，已中斷與已播畢的 xmin 不變，重送僅一筆完成事件 | 1、3 |
| test_resume_scope_and_rollback | resume_session，舊版未另跑 | 異租戶續接與起播拒絕，錯誤 proof 保留佇列。回滾恢復斷線與排隊，同一挑戰可再用。兩種續接目標均保留同案其他會話及已起播結果回報 | 1、3 |
| test_resume_blocks_delayed_start | start_playback，舊版未另跑 | compete 以 pg_blocking_pids 確認第二條連線等待，續接提交後拒絕舊 ID | 1、3 |
| 既有語音與轉接 | 舊版未另跑 | 含 test_transfer_resume_identity、test_transfer_ownership_race 與 test_playback_start_guard | 2、3 |

1. `python -m pytest -q tests/db/full_v1_voice/test_resume_playback_fence.py --tb=short -rs`。
   僅加重現案例的 `306496fc299b42f3e5d2b6eece169c31a7651348` 退出 1，1 敗。
   修正 `56915ddce75d09fdd4c089c78c73c63bdaf7658a` 退出 0，1 過。
   擴充版 `506dce7a4248124ca7b7e29299fd39fc662da4c6` 退出 0，7 過。
2. 擴充版 `python -m pytest -q tests/full_v1/voice tests/voice_validation_test.py --tb=short -rs`，59 過。
3. 擴充版 `python -m pytest -q tests/db/full_v1_voice tests/db/test_voice_multimedia.py --tb=short -rs`，
   113 過（含新增 7），7 則既有 jsonschema 棄用警告。
4. 擴充版 `python3 scripts/validate_repository.py` 通過。第 2–4 項退出 0，各測試組均 0 略過。

候選僅再補本文件。同版 Antigravity2 獨審、hosted CI 與合併由候選流程記錄。
未操作真實電話、部署或執行跨渠道驗收，合併後由 FV1-VOICE 接回。
