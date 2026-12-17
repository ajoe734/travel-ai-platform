# FV1-VOICE-DEV 語音事件排序與續接回歸

基線為 dev `06d487cb9944cb23a52bc35e0ec949a3c37529d0`。依[執行角色 v1.1](../../../docs/requirements/execution-role-v1.1.md)的打斷改口與 A27，以及 [ENG-10](../../voice/README.md) 補測。原卡 FV1-VOICE 接回時，從 [VoiceService](../../../services/voice/service.py) 的回合、播放及續接入口跑[本專項](../../../tests/db/full_v1_voice/test_voice_event_ordering.py)。

[既有語音測試](../../../tests/db/test_voice_multimedia.py)已檢查單次插話、舊 FINAL、WAITING 任務與續接驗證碼。[既有履約測試](../../../tests/db/test_fulfillment_workflow.py)已檢查重啟查核。本次只新增跨事件組合。基線缺少這兩例，沒有既知產品缺陷的修復前後比較。

| 驗收情境 | 正式入口與持久化證據 | 專項案例 |
| --- | --- | --- |
| 播放時插話，另有一段排隊 | `interrupt_for_correction` 經 `voice_repository.interrupt_for_new_demand` 將兩段改為 INTERRUPTED。原 CONFIRMED 轉 SUPERSEDED，Case 需求從 1 到 2，控制者與版本不變。 | `test_late_confirmation_and_playback_after_correction` |
| 改口確認後才收到舊回合與播放回報 | `record_turn` 拒絕欄位完整的舊版 CONFIRMED，`set_playback_status` 拒絕舊段完成及起播。逐列比對日期、人數、金額等完整欄位與新版播放。 | 同上 |
| 訂位送出逾時後斷線、驗證續接 | `resume_session` 回到原 Session，透過 Case、Work 與 `execution_repository.list_tasks_for_work` 重讀同一任務、業務鍵與 DISPATCH/TIMEOUT/UNKNOWN。再次 `dispatch_booking` 被拒，`reconcile_booking` 以原鍵查回成功，保留原嘗試並新增一次 RECONCILE。供應商建立與查詢各一次。 | `test_resume_unknown_booking_only_reconciles_original_dispatch` |

## 執行與限制

使用正式 migration、租戶交易和隔離的 SIP_TEST 合成事件。訂位沿用 ENG-05 合成批准與 ExperienceReservationMock，僅對該連接器包裝呼叫計數。續接後由測試明確呼叫履約查核，未驗證自動排程。晚到情境採舊回合，未接即時查價。可信同意、正式渠道與真實通話、真人轉接及保存政策仍由 FV1-VOICE 驗收。

- 本機執行 `pytest tests/db/full_v1_voice -q -rs` 退出 0，無資料庫連線，0 通過、0 失敗、2 略過。`python3 -m pytest tests/voice_validation_test.py -q` 退出 0，3 通過、0 失敗、0 略過。
- 測試提交 `6efc3cc62926e60d9fc8883dffe54f8eac941468` 在 [PostgreSQL 16 工作 153508080773](https://github.com/ajoe734/travel-ai-platform/actions/runs/49822394444/job/153508080773) 執行 `pytest tests/db -v` 退出 0。上表兩例均 PASSED，專項 2 通過、0 失敗、0 略過，既有語音 6 通過，整套 DB 73 通過、0 失敗、0 略過。
- 本文件提交沿用測試 blob `be8b8c52d26b536a2424d9693a3ecc2209150e24`。最終候選以 PR head 的 Repository validation → db-repository-tests 逐例日誌與 FV1-VOICE-DEV handoff 為準。文件及連結由 `python3 scripts/validate_repository.py` 檢查，退出 0。
