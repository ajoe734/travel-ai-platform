# FV1-VOICE-DEV-2 電話同意與報價綁定 v1

基線為 dev `6ede74940fa246bb3d43febe9ee85d27afe5eb77`，同步至 `e072561`。延續 [ENG-10](../../voice/README.md) 與[事件排序](event_ordering.md)。原卡 FV1-VOICE 從 [VoiceService](../../../services/voice/service.py) 接回，原外部驗收保留。

## 接回契約

1. 在租戶交易內呼叫 `record_turn`，沿用日期、IANA 時區、人數、最小單位金額和幣別五個覆誦欄位。傳入預期需求與接手版本、回應事件 `transcript_ref` 和正式 `quote_id`。傳回值只識別回合。一般 CONFIRMED 僅記錄覆誦，呼叫者不能在欄位中夾帶同意。
2. 由受信任的服務組裝端注入本地 `consent_verifier(tenant_id, transcript_ref)`。它須從獨立來源查回[證詞](../../../services/voice/consent.py)，將完整播報事件、明示回應 EXPLICIT_ACCEPT、辨識可信度、租戶、案件、通話、回合序號、兩個版本、播報目標摘要與期限綁在一起。禁止依本次工具參數現造證詞或在持鎖期間呼叫外部服務。未設定驗證器時無同意。門檻由服務設定，範圍 (0, 1]，保守預設 1，測試使用 0.9。
3. 沿用 migration 0004 的 [quote_snapshot](../../../db/repository/fulfillment_repository.py)。本版可用於電話確認的 content 必須有 offer、service_version、source_ref、terms 非空字串，正整數 quote_revision、當前 demand_revision，以及一致的 service_date、timezone、party_size。以既有 request_hash 重算全部 content（含額外費用等巢狀欄位），核對 content_hash。quote_target 再納入租戶、案件、快照 ID、總額、幣別、精度來源及 UTC 截止時間。ENG-05 accept_order 的簡版快照缺少條款與期限，須先由正式報價來源補齊並重新播報。
4. [voice_repository](../../../db/repository/voice_repository.py) 依序鎖通話與案件，以 append_turn 核對實際序號和回合 ID。沿用 migration 0006 的 JSONB，只有通過 consent_evidence 才寫入 confirmed_fields.consent。明示電話同意無須點擊。任一截止時間到達即失效。
5. 執行層須從權威來源取得目前有效的 current_quote_id，在同一交易呼叫 verify_consent 並傳入租戶、案件、通話和回合 ID。只讀 ACTIVE 通話的最新回合，重新查證詞與快照，經同一判定後逐欄核對留存證據。缺證、撤回、改口、接手、後續回合或換價均不得回退舊證據。此入口不選擇最新報價。執行層仍須獨立驗證 actor、資源、參數、政策與批准，沿原業務鍵處理 UNKNOWN。
6. 訂位確認另由 [booking_confirmation](../../../services/voice/booking.py) 核對決策。決策內容的 `demand_revision` 必須是整數，並等於證詞的 `demand_revision`。verify_consent 只證明回合、證詞與案件同版，不能證明旅客確認的報價也是同一版。版本不同、缺少或型別不符時回傳 None，須重新報價並重新播報。

## 驗收紀錄

| 情境 | 正式路徑與修正 | 重現與結果 | 命令、版本與證據 | 限制 |
| --- | --- | --- | --- | --- |
| 同日同額換條款或版本 | record_turn、quote_target、verify_consent | 基線以 2027-01-01、Asia/Taipei、2 人、1800 TWD 覆誦可退 v1 和不可退 v2，兩次 append_turn 的 confirmed_fields 完全相同，差異斷言退出 1。新版一般覆誦仍相同，另存的證據只認原快照 | 基線 Python probe 以 unittest.mock 替換鎖讀與寫入，呼叫兩次 VoiceService().record_turn，逐次比較 append.call_args_list 的 confirmed_fields。新版見下列 test_same_date_and_total_different_offer 與 test_recheck_current_quote_and_scope | 舊測只觀察寫入參數，未推論有交易 |
| 可信接受、沉默、低可信、到期 | consent_evidence、latest_turn | 明示接受可跨交易重驗，沉默與低可信不補發，兩種期限取較早者 | test_expiry_is_exclusive、test_unverified_replay_never_upgraded，見下列 A、B | 合成證詞 |
| 租戶、案件、晚到與接手 | lock_session_and_case、interrupt_for_correction | 跨案件快照與不同租戶拒絕。改口後拒絕舊回合，接手後拒絕舊通話操作 | test_foreign_quote_even_with_matching_target、test_invalidation，見 B | PG 使用 SIP_TEST |
| 案件租戶獨立核對 | 鎖讀回傳 tenant_id，判定同步核對 | e48ad26 的查詢已限制租戶，但單獨傳入異租戶同 ID 案件時純函式仍通過。新增 test_case_must_belong_to_same_tenant，修正前 1 失敗、27 通過，修正後通過 | python -m pytest tests/full_v1/voice -q --tb=line 退出 1 → efd0650 見 A | 純函式反例 |
| 插話、重撥、UNKNOWN | 原事件排序與續接測試 | 舊播放與確認拒絕，原鍵查核成功，供應商建立一次 | test_voice_event_ordering.py 兩例與 test_voice_multimedia.py 六例，見 B | 供應商為既有 mock |

- A 於 efd0650 執行 `python -m pytest -q tests/full_v1/voice tests/voice_validation_test.py tests/db/full_v1_voice tests/db/test_voice_multimedia.py` 退出 0，31 通過、0 失敗。本機未設 PG，18 略過。
- B 於 196a1c4f83e8d60596d6b96c7a2d50165b9a8f10 的 [PG 工作](https://github.com/ajoe734/travel-ai-platform/actions/runs/50068251937/job/154356601463) 執行 `pytest tests/db -v` 退出 0，139 通過，含同意 10、排序續接 2、既有語音 6，語音 0 失敗、0 略過。此版早於案件租戶顯式核對，最終版以 handoff 的同 SHA 日誌為準。
- 未進行真實電話、STT、交易、部署或外部驗收。正式證詞來源與當前報價選擇由 FV1-VOICE 接回。
- 文件版執行 `python3 scripts/validate_repository.py` 退出 0，12 份原檔、426 個文件連結與 5 個 JavaScript 檢查通過。

## 決策版本核對（VOICE-E2E-TRAVEL-01-DEV-54）

原卡 `VOICE-E2E-TRAVEL-01`，基線 `10a28bf6ab9186890a0600bef825e055356f8643`。以版本 1 接單後將案件改為版本 2，再以版本 2 的 CONFIRMED 回合與證詞確認版本 1 的決策。

| 情境 | 基線 | 現行案例 |
| --- | --- | --- |
| 新回合確認舊決策 | booking_confirmation 回傳確認證據，見重現提交 `888d20dccd14d549757e63e8167590eef6fcffa8` | test_new_turn_needs_decision_of_same_revision，涵蓋舊版、同版、缺少、文字與布林值 |
| Gateway 提案 | 未另跑基線 | test_gateway_proposal_needs_current_decision，舊決策時 booking.propose 拒絕，沒有 customer_consent，決策維持 PENDING。同版決策通過同一檢查 |

案例位於 [test_booking_confirmation.py](../../../tests/db/full_v1_voice/test_booking_confirmation.py)，命令與同版 CI 記於本卡 PR。證詞與媒體皆為合成，不登錄為 `native_voice_media` 或 `real_channels`。
