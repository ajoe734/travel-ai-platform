# FV1-VOICE-DEV-12 真人接手後重撥

從指定基線 `c69892364a6c8631f63c604676f194e89a883aca` 快轉至
`6909ac623ef14dbc2cfeb04ad14ac0a734d963e2`，兩版語音服務與播放 repository 相同。
本修訂補充[起播守門](playback_start_guard.md)及[等待提示](query_progress.md)。

## FV1-VOICE 接回位置

[VoiceService.create_session](../../../services/voice/service.py) 保存當時的 owner_revision。
若真人先接手，新會話也會拿到相同版本。[Case.current_owner](../../domain/case.schema.json)
才記載現任回覆者。[ActorRef](../../domain/common/identifiers.schema.json) 的 AI 角色為
AI_AGENT，actor_id 為小寫標準 UUID。EMPLOYEE、轉接流程既有的 HUMAN_MERCHANT、
其他角色及缺失或無效的識別值均不得發話。本卡不改寫轉接資料。

- [voice_repository.lock_session_and_case](../../../db/repository/voice_repository.py)
  在同一租戶交易先鎖會話、再鎖案件，連同版本讀取
  [case_record.current_owner](../../../db/migrations/0001_tenancy_and_core_case.up.sql) 的 JSONB。
  VoiceService._lock_playback 與 repository.start_playback 都從該筆案件呼叫
  ai_owns_case，再由 playback_allowed 同時檢查 ACTIVE、需求版本及回覆權版本。
- 母卡的接單端用 create_playback 排隊，拒絕時收到 VoiceStateConflict。
  query_progress 的 STARTED、WAITING 被拒時回傳 None，不產生文字、音訊、播放列或查詢事件。
  音訊端仍須以原 ID 經 set_playback_status 要求 PLAYING，交易提交後才播報。
  拒絕不改排隊列。take_over_ownership 交還時再遞增版本，舊會話即使角色恢復仍過期。
- 查詢 COMPLETED 沿用同需求及所有權版本的收尾規則，可在斷線後停止提示。
  已起播的 PLAYED／INTERRUPTED 回報仍走結果入口，可在換人後記錄。
  通話啟用與真人接通不以 AI 發話資格為條件。

## 修復與驗證

隔離 PostgreSQL 16.2，僅私有 Unix socket，正式 migration 0001–0014，app_role 與合成 WEBRTC。
[重撥測試](../../../tests/db/full_v1_voice/test_redial_human_ownership.py)先斷線，
另一連線提交真人接手，再以正式服務建立同案 ACTIVE 通話並確認版本相等。
舊排隊列用 repository.create_playback 單獨準備，避免上游拒絕掩蓋起播缺陷。

| 驗收情境 | 原始碼與案例 | 舊版 → 修正版，或新增回歸結果 | 命令與範圍 |
| --- | --- | --- | --- |
| 同版重撥 | create_playback，test_redial_queue | 1 列 QUEUED → 拒絕、0 列 | 1，合成通話 |
| 到期語音與純文字 | query_progress，test_redial_wait | 三秒後兩種皆回文字，各寫 Started、Waiting 共 2 筆，播放分別 1、0 列 → 皆 None、0 事件、0 播放 | 1，控制服務時鐘 |
| 舊列獨立起播及交還 | start_playback，test_legacy_start_and_handback | 1 列 PLAYING → 拒絕、1 列 QUEUED。交還後仍拒舊列與舊會話排隊，新會話 1 列 PLAYING | 1、2，交還在修正版續驗 |
| 角色、租戶、接通 | ai_owns_case、request_transfer、apply_transfer_result | 9 種非 AI 或異常資料均拒排隊與起播，異租戶不可讀，原租戶接通 CONNECTED，0 播放 | 2，合成回執 |
| 競爭與改口 | [起播](../../../tests/db/full_v1_voice/test_playback_start_guard.py)及[跨通話改口](../../../tests/db/full_v1_voice/test_case_wide_correction.py) | 雙連線以 pg_blocking_pids 確認等待接手或斷線，提交後仍 QUEUED。跨會話改口兩種順序均過 | 2，正式鎖 |
| 已送結果與斷線收尾 | test_result_scope_and_terminal_states、test_query_completion_after_disconnect | 換人後已播列可回報 PLAYED，斷線後提示 INTERRUPTED 並保留 3 筆查詢事件 | 2、3，無電信 I/O |

1. `python -m pytest -q tests/db/full_v1_voice/test_redial_human_ownership.py --tb=short -rs`。
   舊版加反例 `3c86e3fc24e158f290283c3ee124b6ca63fbaab6` 退出 1，0 過、4 敗。
   以 `-vv --tb=long` 複核列數。修正 `b1d0355dd529fd2d6a5f110d26144fb92c2a7ec8` 退出 0，4 過。
2. 擴充測試版 `ef90dacaa783c6119175d733dd0bc50291cac87b`，
   `python -m pytest -q tests/db/full_v1_voice/test_{redial_human_ownership,playback_start_guard,case_wide_correction}.py --tb=short -rs`
   退出 0，26 過，含本卡 15 例。
3. 同版 `python -m pytest --import-mode=importlib -q tests/db/full_v1_voice tests/db/test_voice_multimedia.py tests/full_v1/voice --tb=short -rs`
   退出 0，149 過。分開重跑資料庫目錄與多媒體檔 93 過，單元目錄 56 過，均退出 0。
   7 則既有 jsonschema 棄用警告。上述各次皆 0 略過，修正版皆 0 敗，範圍重疊不累加。

候選僅再補本文件。候選 SHA 與 PR 由 handoff 記錄，同版 CI、Antigravity2 獨審及合併由既有流程收錄。
未連接真實電話、部署或代驗 FV1-VOICE，原卡與其候選維持原狀。
