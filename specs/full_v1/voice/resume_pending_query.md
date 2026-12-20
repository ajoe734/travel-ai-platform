# FV1-VOICE-DEV-17 續接後的首次等待提示

基線為 dev `8c180ef31dd85fb8c334e81bd1989c29d9892e6c`。本修訂補充
[查詢事件](query_progress.md)與[續接時取消舊佇列](resume_playback_fence.md)。
原流程只會中斷已排隊的音訊。若斷線前只收到 STARTED，續接仍保有原 demand_revision，
舊 WAITING 就能首次產生文字及播放列。

## FV1-VOICE 接回位置

接單查詢端沿用 [VoiceService.query_progress](../../../services/voice/service.py)。
成功續接後，舊計時器收到 None 就不顯示文字、不排音訊。重送舊 STARTED 不會重設計時。
若確認仍需提示，以新 query_id 送 STARTED，重新計滿兩秒。無音訊時只提示一次文字。
原查詢照實回報 COMPLETED。提示失效不取消外部操作，也不觸發重送或推定完成。

1. 服務沿用 _lock_playback 的會話與案件鎖、控制權、需求版本及通話狀態檢查。
   鎖定後由 [resume_count](../../../db/repository/voice_repository.py) 讀同租戶及會話
   已消耗的 voice_resume_challenge 筆數。只有 resume_with_challenge 成功提交才會
   讓其他交易看到增加。驗證失敗、斷線、發出挑戰及回滾都不增加次數。
2. [apply_progress](../../../services/voice/query_progress.py) 在 schema 1 的
   VoiceQueryStarted.payload 新增整數 resume_count。WAITING 須比對相等才可產生
   文字、播放列與 VoiceQueryWaiting。舊版事件缺欄位視為零，已有續接紀錄時保守略過。
   此判定依賴現有已消耗挑戰紀錄在會話期間保留。時間只用於兩秒門檻。
3. COMPLETED 沿用原聚合鍵、去重及播放收尾規則。沒有新增計時器、資料表或外部呼叫。
   真實電話、聯絡授權和跨渠道驗收仍由母卡 FV1-VOICE 負責。

## 驗收紀錄

[跨交易測試](../../../tests/db/full_v1_voice/test_resume_pending_query.py) 使用正式 migration、
tenant 交易、合成 WEBRTC 及可控服務時鐘。舊版 A 為
`cc77c7bf74ec7404a1c0d63d8d153727a9b61b70`，只新增重現案例。
修正版 B 為 `175aa4c4549e904350bafcba284cda9d03175e72`。

| 觸發情境 | 正式入口及檢查 | 證據 |
| --- | --- | --- |
| STARTED 斷線，成功續接後兩秒首次 WAITING | test_first_wait_after_resume 核對回傳、播放列及 outbox。A 兩例均回過時文字，有聲另回播放 ID | [A PostgreSQL 16](https://github.com/ajoe734/travel-ai-platform/actions/runs/50214949735/job/154868299733)，pytest tests/db -v 退出 1，683 通過、2 失敗、0 略過 |
| 新 ID、完成先到、舊查詢重送與收尾 | 同一測試驗證新提示只送一次，舊查詢僅有開始與一次完成，文字替代不補播 | B |
| 失敗、回滾、同案件其他會話 | test_failed_and_rolled_back_resume 核對成功次數、事件及其他會話正常提示 | B |
| 續接與等待並行 | test_wait_blocked_by_resume 以兩條連線確認等鎖後丟棄提示 | B |
| 已提示、改口、真人接手 | test_resume_playback_fence、test_query_progress、test_redial_human_ownership | B |

B 本機 `python -m pytest tests/full_v1/voice tests/voice_validation_test.py -q`
退出 0，59 通過、0 略過。`python -m pytest tests/db/full_v1_voice tests/db/test_voice_multimedia.py -q -rs`
退出 0，因未設定 DSN，0 實跑、126 略過。資料庫結果以 hosted 工作流程為準。

[B PostgreSQL 16 逐例紀錄](https://github.com/ajoe734/travel-ai-platform/actions/runs/50215206164/job/154869143773)
執行 `pytest tests/db -v` 退出 0，687 通過、0 失敗、0 略過、9 警告。
其中語音及多媒體 126 例全過，含本次 4 例。B 的 validate 與 db-migration-lifecycle 皆通過。
候選只補本文，`python3 scripts/validate_repository.py` 退出 0。最終同版 CI、Antigravity2
獨審與合併結果以 PR 及 FV1-VOICE-DEV-17 的候選紀錄為準。
