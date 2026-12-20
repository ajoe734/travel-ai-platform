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

## FV1-VOICE 接回 v1.0

基線 `7b2c0053dcc40f57fb26f301e8fe1334fb344f70`，依[第一版 §7](../../../docs/architecture/travel-ai-operating-heart/12-first-release-complete-system.md)與[驗收表](../../../docs/architecture/travel-ai-operating-heart/14-full-v1-acceptance.md)補齊跨流程接續。沿用 0002、0005、0006 與 ENG-10，不新增通話資料表。下列服務方法由已核對身分與案件存取權的組裝端，在原租戶交易內呼叫。模型不得提供政策、證詞或權限查詢實作。

### 介面契約

- [MediaPolicy](../../../services/voice/media.py) 由本地 `media_policy_lookup(tenant_id, case_id)` 提供。只接受布林值，已配置但查無政策即拒絕。未配置時沿用 ENG-10 合成即時及音訊訊息入口，普通逐字稿預設不留存。錄音仍依 [recording_policy](recording_policy.md) 與告知狀態獨立判定。合成即時僅 WEBRTC、SIP_TEST，音訊訊息沿用非同步隔離、掃描及去重。
- `record_turn` 接收合成辨識 PARTIAL、FINAL、CONFIRMED。商家端 `media_events` 回傳原通話的辨識、播放、轉接、付款交接、錄音、通話狀態及同案音訊訊息的當前文字投影，不提供檔案、逐字稿、付款網址或實際付款保證。它不是歷次狀態轉換的稽核日誌。查詢以 `VoiceQuery` outbox 保存各次事件。`query_progress` 在 STARTED 指定 GENERAL、PRICE、AVAILABILITY、RESULT，等待滿兩秒才提示一次。無音訊時只回文字。
- [電話證詞](../../../services/voice/consent.py) 的 BookingAttestation 由獨立驗證端提供，必須包含完整報價摘要、決策 ID、完整交易覆誦摘要、需求與權屬版本、有效時間及可信明示回答。正式 QuoteCatalog 使用 terms.service_date、terms.timezone，缺少時不推測。獨立確認事件使用 `confirmation_ref`，可關閉逐字稿，僅存事件識別。舊合成驗證器在未配置政策時沿用 transcript_ref 作為證詞事件鍵，該鍵不得含逐字稿內容。
- 授權端的 `confirmation(tenant, evidence_ref)` 以同一交易、通話、決策與回合 ID 呼叫 [booking_confirmation](../../../services/voice/booking.py)。由最新決策與原報價重建交易摘要，交由共用授權層另驗主體、nonce、商家授權與派送。授權前及派送前均重驗。任何未決外部操作阻止新同意執行，僅允許當前報價首次派送於取得租約且尚無 DISPATCH 時完成重驗。
- `interrupt_for_correction` 使原案舊播放、回合與同意失效。同權屬版本有斷線通話時，新連線啟動不能代替 `resume_session` 核身。成功核身使同輪其他碼過期。斷線及核身成功回傳內部 `continuation`，含原任務、操作鍵、責任、授權回覆安排及下一步。有任務時，改口與斷線另存 `VoiceContinuationRequested`。REVALIDATE 要求重驗，RECONCILE 沿用原鍵查核，WAIT_SOURCE 等來源回覆，READ_RESULT 讀取終態。此事件不授予重送或聯絡權限，接續方須重讀當前狀態與有效授權。無值班者沿用 [transfer_followup](transfer_followup.md) 的原案 Work 及送達條件。

### 驗收與證據

| 驗收 | 來源與修改位置 | 重現與回歸 | 命令及證據 | 限制 |
| --- | --- | --- | --- | --- |
| 015、016、033、034、049 | VoiceService、voice_repository、query_progress | 既有跨會話改口、真人接手及交還版本測試，新增 test_query_topic_and_durable_text | A 至候選，test_voice_event_ordering、test_case_wide_correction、test_redial_human_ownership、test_continuation | 來源人工修改由履約層重讀，未接真實渠道 |
| 058 | consent、booking、AuthorizationService、FulfillmentService | 新增 test_phone_to_customer_consent 以同意與改口兩路核對實際模擬名額，既有沉默及低信心反例保留 | test_booking_confirmation、test_consent_binding 與本機單元 | 商家身分、電話證詞與供應商為合成 |
| 017、018、035、049 | resume_with_challenge、continuation、transfer_followup | A 同輪第二碼能跨斷線，B 起失效。新增同案新建通話防繞過，UNKNOWN 查核保留唯一操作，未接保留送達責任 | test_continuation、test_voice_event_ordering、test_transfer_followup | 無真實外呼、退款或通知，履約查核由測試明確喚醒 |
| 019、059、060 | MediaPolicy、start_playback、media_events | A 撤權後仍能起播，B 起拒絕。查驗分流、兩種逐字稿設定、關閉錄音及付款連結不外洩 | test_continuation、test_recording_policy、test_payment_handoff_session | 僅後端文字替代，未驗瀏覽器、真實音訊與電信能力 |

A 為 `f4639929cd9e835d548e0da37e5bf33228373798` 的 [hosted 重現](https://github.com/ajoe734/travel-ai-platform/actions/runs/50603325022)。正式 PostgreSQL 執行 `pytest tests/db -v` 退出 1，907 通過、3 失敗，均為上述核身碼及兩種逐字稿設定下的撤權起播。其餘新增驗收屬功能擴充，無舊版同名案例。

B 為 `3692cebc19b1e7fedc37b2f65d955af5db5b86ac` 的 [核身與政策修正](https://github.com/ajoe734/travel-ai-platform/actions/runs/50603663252)。C 為 `a149854e123424fa405f44eb87fcfdb2c853af68` 的 [派送驗收](https://github.com/ajoe734/travel-ai-platform/actions/runs/50603863703)。候選以 PR head 的 Repository validation 為準，逐例 PostgreSQL 結果見 db-repository-tests，機器交接引用對應 run。

本機產品碼 `f3dd82fdb5020915709e2e1e14e8bb2d0d539e47` 執行 `python -m pytest -q tests/full_v1/voice tests/voice_validation_test.py` 退出 0，95 通過。`python -m pytest tests --ignore=tests/db -q` 退出 0，3038 通過，另有 298 個子測試通過、1358 個警告。單元與 DB 同時以預設 pytest 匯入模式收集會因同名模組衝突，改依 CI 分開執行。`python -m pytest -q tests/db/full_v1_voice tests/db/test_voice_multimedia.py` 本機未設定資料庫，158 略過，非通過證據。文件更新後 `python3 scripts/validate_repository.py` 與 `git diff --check` 均退出 0。未部署、未執行真實交易或商家／旅客聯絡。

B 的 PostgreSQL 退出 1，910 通過、1 失敗。A 的三項反例全數轉綠。唯一失敗是新增測試對 ExperienceReservationMock.account 唯讀屬性賦值，未到同意判斷，不能視為產品缺陷重現。C 與 `0961221` 仍含該測試設定。後續改由建構函式傳入帳號，本機以同一合成帳號與 QuoteCatalog.quote、matches_snapshot 檢查 2 人報價 200000 最小單位及一致性，退出 0。派送反例使用正式 case_repository.revise_demand 模擬其他入口先改口，原回合仍是 CONFIRMED，單靠需求版本變更就須拒絕。通話本身的改口仍由 test_consent_binding、test_voice_event_ordering 覆蓋，避免與另案 FV1-VOICE-DEV-22 的改口代次介面並行增加呼叫端。

### PR #270 退修第 2 輪，案件鎖與派送重驗

Antigravity 審查 `fda2ecea92b11abf553ec5c3701d64a7ce795f42`。同步 dev `08a9334` 的續接代次後，以 `6c4ce96aee39cdc38b2bb144d651c11ed9a153b7` 保留原鎖序重現，修正在 `d696bddf51148e4f15243e964f0892d1277778ea`。以下案例位於 `tests/db/full_v1_voice/test_booking_confirmation.py`，使用正式 migration、app_role 和獨立 worker 交易。只合成電話證詞、媒體政策與供應商結果。

| 觸發與驗收 | 實作依據 | 舊版風險與修正後判準 | 驗證位置 | 限制 |
| --- | --- | --- | --- | --- |
| Finding 1，015、016、058 | FulfillmentService.dispatch_booking 經 check_booking_resources、mark_booking_dispatched、booking_confirmation 到 VoiceService.verify_consent | TX1 持有案件共享鎖，舊版插話持有通話再等案件。lock_session_and_case 現以不加鎖子查詢定位案件，鎖案件後按租戶與案件重核通話。插話先提交須拒絕派送且名額不變，TX1 先提交則原任務須進 RECONCILE | test_dispatch_first、test_correction_first 以 pg_blocking_pids 驗證阻塞，派送先行時使用履約既有 TX2 前中斷點 | 不送真實訂單 |
| Finding 1，058 | verify_consent、latest_turn | 原重驗要求排他鎖。改為案件、通話、最新回合一律 FOR SHARE，兩個讀者可同時重驗 | test_concurrent_confirmation_readers | 限同案同意讀取 |
| 轉接，017、035、049 | set_transfer_status | 舊回執先鎖轉接。現先查歸屬，再依案件、通話、轉接取鎖並重核 session_id | test_transfer_resume_identity、test_connected_receipt_replay | 合成回執 |
| 建議補測，058 | case_actions、verify_consent、booking_confirmation | 原拒絕規則保留，已記 DISPATCH 的 EXECUTING、UNKNOWN、WAITING 均須在兩個入口回傳 None | test_dispatched_consent_cannot_be_reused | WAITING 由模擬供應商回覆 Pending |

舊版 [push 執行紀錄](https://github.com/ajoe734/travel-ai-platform/actions/runs/50606437770) 與修正版 PR #270 head 的 Repository validation 分別執行 `pytest tests/db -v`。實際退出結果、候選 SHA 與 run 編號由本輪交接記錄對照，先前候選綠燈不沿用。本機無資料庫 URL，該檔案內 8 例均略過。修正版產品碼執行 `python -m pytest -q tests/full_v1/voice tests/voice_validation_test.py` 退出 0，95 通過。其餘驗收沿用上表範圍，未接真實電話、金流或通知，未執行瀏覽器及部署。

| 本輪實測 | 原鎖序 6c4ce96 | 修正版 0d282de1d1d33ea2a9ab6ffe9f9c2a1720525ef5 |
| --- | --- | --- |
| Finding 1 與轉接回歸 | [push](https://github.com/ajoe734/travel-ai-platform/actions/runs/50606437770) 及 [PR](https://github.com/ajoe734/travel-ai-platform/actions/runs/50606442015) 的 db-repository-tests 均退出 1，942 通過、2 失敗。派送先行出現 DeadlockDetected，並行讀者出現 LockNotAvailable，改口先行通過 | [PR 50606586629](https://github.com/ajoe734/travel-ai-platform/actions/runs/50606586629) 的 db-repository-tests 退出 0，947 通過，含上述三例及轉接回歸。migration lifecycle 成功 |
| 已派送三態 | 既有邏輯補測，舊版未含這三例 | 同一 PR run 的 test_dispatched_consent_cannot_be_reused 三例逐一通過，該檔案共 8 例通過 |
| 非資料庫回歸 | 原鎖序 PR 的 validate 通過，無法驗證列鎖 | 本機及同一修正版 PR 的非資料庫 pytest 均為 3085 通過，退出 0。本機命令為 `python -m pytest tests --ignore=tests/db -q`。另執行 `python3 scripts/validate_repository.py`、`git diff --check origin/dev...HEAD`，均退出 0 |
