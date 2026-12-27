# FV1-VOICE-DEV-4 語音查詢等待提示

核對基線 `5890e492d38d5148cdc7a33d7cfe67b766414b6f`，快轉至 dev
`43d2e9091216ad52d5e26aced736abeda200c030`，兩版語音服務與播放 repository 相同。
依[通話文字狀態](../../../docs/architecture/travel-ai-operating-heart/13-full-v1-uiux.md)
與[既有中斷契約](event_ordering.md)補上等待事件。

## FV1-VOICE 接回位置

搜尋 services、db、tests 與 specs/full_v1，原有 `create_playback` 由語音排序與多媒體測試呼叫，
未找到獨立等待提示產生器。接單查詢端在 tenant 交易呼叫
[VoiceService.query_progress](../../../services/voice/service.py)，固定 tenant、session、
開始時的 demand_revision 和每次查詢唯一的 query_id。計時器重送沿用原值，不讀新版覆蓋。

1. 送 STARTED，可信服務時鐘記下起點。仍在查詢時送 WAITING。本版採兩秒門檻
   （工程預設，非供應商 SLA），提前觸發可再試。首次到期回傳「正在查詢，請稍候。」
   的 text、同文 speech 和已排隊的 playback_id。無音訊傳入 `audio_available=False`，
   後兩者為空，仍消耗這次提示。其他情況回傳 None。
2. 交易提交後顯示文字，音訊端只用該 ID 經 `set_playback_status` 成功切至 PLAYING
   才播報，拒絕時丟棄。不可另呼叫 create_playback 重排，outbox 也不觸發第二次播報。
3. 查詢結束即送 COMPLETED，不代表交易成功。完成先到也保留終態，已排隊或播放中的
   該提示轉 INTERRUPTED。改口沿用 interrupt_for_correction，停止舊版播放並遞增需求版本。
   中斷不取消外部操作。接單、渠道計時與停播訊號、真實通話驗收留給 FV1-VOICE。

[等待判定](../../../services/voice/query_progress.py)在通話與 Case 鎖內使用 migration 0005
的 outbox_event，按租戶、VoiceQuery、UUIDv5(session, 需求版本與查詢 ID) 讀最後事件。
VoiceQueryStarted、VoiceQueryWaiting、VoiceQueryCompleted 採 schema 1，依序遞增，
只記通話與播放參照及版本、時間等中繼資料。與 migration 0006 的 voice_playback 同交易，
不寫 voice_turn、音檔或逐字稿。一般播放與提示共用版本、控制者與 ACTIVE 檢查，
同版本完成可在斷線時收尾。服務重建後仍可去重。

## FV1-RETIRE-DUPLICATES-DEV-3 網關接回

等待提示仍只有 `TravelGateway.query_progress` → `VoiceService.query_progress` →
`apply_progress` 這一條入口；網關的 `audio_available` 是**必填**的可信媒體狀態，
不從模型、工具引數或錄音同意推定。網關先拒絕非 `bool` 值，並在寫入前將原值傳遞
給服務。`False` 到達兩秒門檻時仍只寫一次 `VoiceQueryWaiting`，回傳 text，且
`speech`、`playback_id` 都是空值，沒有 `voice_playback` 列。此等待已消耗，即使
後續媒體恢復或 Gateway 重建也不可補播或重複提示。

網關在呼叫前同樣檢查 pending media projection、連線世代、ACTIVE 與 AI 控制權；
改口、完成、斷線、真人接手或跨租戶不會另造等待提示。渠道實際的起停播與真實媒體
仍由 DEV-72 與母卡驗收，本卡未部署或撥號。

## 驗證紀錄

[模擬測試](../../../tests/full_v1/voice/test_query_progress.py)替代資料庫讀寫與時間，
[資料庫測試](../../../tests/db/full_v1_voice/test_query_progress.py)使用正式 migration、
租戶交易、合成 WEBRTC 及可控制時鐘。以下實作與測試版本為
`02bda263fdaed1f5a6c979fb611b3299a0123575`，候選另補本文件。

| 觸發情境 | 正式入口與結果 | 證據 |
| --- | --- | --- |
| 改口後新排舊段、換手或斷線 | 舊版 create_playback 均未拒絕，新增 _lock_playback 後全部拒絕 | dev 43d2e909 套用 test_late_enqueue_rejected，python -m pytest tests/full_v1/voice/test_query_progress.py -q 退出 1，3 失敗。e618fb5 同命令退出 0，3 通過 |
| 等待與文字替代 | 新增 apply_progress，1999 ms 不排，2000 ms 同文提示或純文字 | test_wait_clock_and_retries、test_declined_recording_and_completion |
| 重複計時與重啟 | STARTED 不重設，WAITING 不重播，純文字後恢復音訊也不補播 | 同上，跨租戶拒絕及跨交易重建 VoiceService |
| 改口、完成與晚到 | 同查詢 ID 可在新版提示，舊版、快速完成或先收到完成皆不排 | test_correction_and_out_of_order_completion |
| 拒絕錄音 | DECLINED 保持不變，提示可用，無回合或逐字稿 | test_declined_recording_and_completion |

新增事件在基線無入口。以 db/requirements.txt 建立環境後，本機
`python -m pytest tests/full_v1/voice tests/voice_validation_test.py -q` 退出 0，47 通過。
`python -m pytest tests/db/full_v1_voice tests/db/test_voice_multimedia.py -q -rs`
因未設定資料庫連線，26 略過、0 通過。

[Hosted PostgreSQL 16 逐例紀錄](https://github.com/ajoe734/travel-ai-platform/actions/runs/50097083046/job/154458500429)
執行 `pytest tests/db -v` 退出 0，234 通過、0 失敗、0 略過、9 警告。
其中新增 3 例，語音排序 2、同意 10、轉接 5、既有多媒體 6 例均通過。
`python3 scripts/validate_repository.py` 退出 0。最終候選同版 CI 與獨審以 PR head 及 handoff 紀錄為準。

## FV1-RETIRE-DUPLICATES-DEV-3 驗證紀錄

基線 `c3e2429b` 的 `TravelGateway.query_progress` 沒有 `audio_available`，因此呼叫
`VoiceService.query_progress` 時會使用服務層預設 `True`；等待門檻到達時會建立播放列。
本卡候選改為網關必要參數，測試只經由網關入口呼叫。下列本機測試使用
`/tmp/fv1-retire-duplicates-dev-3-venv`（Python 3.12、pytest 8.3.4、psycopg 3.2.3）。

| 驗收／觸發 | 修改與修正版結果 | 命令與證據 | 未驗限制 |
| --- | --- | --- | --- |
| 無音訊 1999／2000 ms | `TravelGateway.query_progress` 將 `False` 原樣傳入；1999 ms 無結果，2000 ms 僅回 text，`speech`／`playback_id` 為空 | `tests/full_v1/voice/test_travel_gateway.py` 的 `test_gateway_query_progress_passes_trusted_audio_once[False]`，84 passed | 無 |
| 有音訊、重送、恢復及 Gateway 重建 | 有音訊仍建立一次播放；已消耗提示即使恢復音訊或以新 Gateway 讀同一持久狀態也不補播 | 同一單元案例 `[True]`／`[False]`，84 passed | 真正 PG 寫入待 hosted CI |
| 型別與 media projection 邊界 | 非 bool 在資料庫 control 前拒絕；pending projection 拒絕等待事件 | `test_gateway_query_progress_rejects_non_boolean_audio`、`test_pending_turn_precedes_correction_and_owner_change`，84 passed | 無 |
| 完成先到、舊世代、斷線、跨 tenant 與真人接手 | 完成先到為終態；非 ACTIVE、舊 connection generation、非本 tenant route 或 HUMAN 控制權都不會進入等待寫入 | `test_gateway_query_progress_completion_before_waiting_is_terminal`、`test_gateway_query_progress_rejects_old_generation_inactive_and_cross_tenant`、`test_gateway_query_progress_stays_silent_after_human_takeover`，84 passed | 改口維持既有 PG gateway 回歸；本機 PG 不可用 |
| PostgreSQL gateway 路徑 | 新 `test_gateway_wait_without_audio_is_text_only_and_persists_across_rebuild` 驗 voice_playback 為零、兩筆 VoiceQuery event、重建不補播 | `pytest tests/db/full_v1_voice/test_travel_gateway_pg.py -q -rs`：22 skipped，exit 0 | `ENG02_ADMIN_DATABASE_URL`／`DATABASE_URL` 未設定；需同 SHA hosted PostgreSQL CI |
| 語音與文件回歸 | 既有語音單元與 repository 靜態檢查均通過 | `pytest tests/full_v1/voice -q`：239 passed；`python3 scripts/validate_repository.py`：passed | CI、真實媒體、撥號及部署均未執行 |

接回母卡時，將候選 SHA、異家審查與 hosted PostgreSQL／完整 CI 結果一併記入。
