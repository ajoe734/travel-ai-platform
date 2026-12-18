# FV1-VOICE-DEV-11 跨通話改口回歸阻塞

父卡無前置依賴。唯一失敗是舊測試仍要求保留排隊狀態。父卡四項 `write_scopes` 未含該檔，依 [協作規範 §0.7](../../../AI_COLLABORATION_GUIDE.md) 由 Supervisor 擴充。本卡只記錄定位與接續，不變更父卡分支。

## 最小重現與修正邊界

父卡 [11ce2b92](https://github.com/ajoe734/travel-ai-platform/tree/11ce2b921f9bd60e09cc73a60d1d3d6f5d0ce808) 的 [test_other_session_correction](../../../tests/db/full_v1_voice/test_playback_start_guard.py#L72) 在第一通排隊，由同案第二通改口。VoiceService.interrupt_for_correction 以鎖定案件的 ID 呼叫 voice_repository.interrupt_for_new_demand，透過 voice_session 限定租戶及案件，中斷舊版 QUEUED、PLAYING。拒絕舊版起播後，新版已能起播，讀回舊列才失敗。

1. Supervisor 重新核對平行任務，保留原四檔並將 `tests/db/full_v1_voice/test_playback_start_guard.py` 加入父卡寫入範圍，再恢復派工。若合併前仍未擴充，請先在本卡設定 `resolved_parent_status=blocked`、`resolved_parent_waiting_for=Codex`，將本段接續要求寫入 `resolved_parent_next`。
2. Codex 在父卡只將第 82 行期望改為 INTERRUPTED。保留第 78 行 VoiceStateConflict、第 83 行新版 PLAYING，以及第 68 行斷線、關閉、轉接、接手仍為 QUEUED。
3. 在隔離 PostgreSQL 先跑 `python -m pytest -q tests/db/full_v1_voice/test_playback_start_guard.py::test_other_session_correction`，再跑 `python -m pytest --import-mode=importlib -q tests/db/full_v1_voice tests/db/test_voice_multimedia.py tests/full_v1/voice --tb=short -rs`。核對兩種鎖序、終態、跨案及租戶隔離，更新父分支的 [原驗收紀錄](https://github.com/ajoe734/travel-ai-platform/blob/11ce2b921f9bd60e09cc73a60d1d3d6f5d0ce808/specs/full_v1/voice/case_wide_correction.md)，跑 repository validation，同版交 Antigravity2 與 CI。

## 2026-12-17 UTC 核對

| 驗收項 | 依據與結果 | 限制 |
| --- | --- | --- |
| 失敗定位 | `gh run view 50155077334 --log-failed` 退出 0。[父卡 DB](https://github.com/ajoe734/travel-ai-platform/actions/runs/50155077334) 446 過、1 敗，第 82 行實得 INTERRUPTED，預期 QUEUED。 | 本卡未改測試，修正版待父卡實跑。 |
| 範圍 | dev 2519d4e7 與父分支上述測試檔 `git diff --exit-code` 退出 0。以 ai-status.sh list、show 核對 FV1-CHANNELS-DEV-8、FV1-BOOKING-DEV-8、FV1-REUSE，均未涵蓋該檔。 | 僅代表查核當下。 |
| 父卡接續 | release 0368ab98 的父卡 note 遭拒，派工 worker 不能跨卡寫入。以 assign 設定本卡接續欄位也遭拒，僅允許 lifecycle 命令。父卡原 next 已要求擴充同檔。 | 請 Supervisor 在合併前處理上述接續設定。 |
| 文件交付 | `python3 scripts/validate_repository.py` 與 `git diff --cached --check` 結果、提交、分支和 PR 見本卡交接。 | 無產品變更，未執行資料庫、電話、供應商或部署驗收。 |
