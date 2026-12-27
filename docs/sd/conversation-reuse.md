# 文字與語音接續的現行寫入路徑

FV1-REUSE-DELTA／UCV-01，2026-12-21。基線為 Travel dev `7ef5679842779f15f32160cf98b07d9bc806af99`。以下路徑相對 repo 根目錄。#27 的 ADR 0007–0009 是規劃輸入，尚未併入此版。新增設計只補跨渠道聚合、交付和控制權的缺口，保留 Case、Work、訂單及授權的原有主鍵。詳見[既有領域關係](../../specs/domain/relationships.md)及[語音限制](../../specs/voice/README.md)。

## 從請求到持久資料

沿 `services/application/__main__.py:create_dev_application`（現行統一委派 `services/application/threads.py:create_application`）的注入追查。店別設定才接上 Journey。HTTP 入口為 `services/application/http.py:Application._dispatch`，讀取列表和單筆另走 `_rows → Journey.overview` 和 `_work → trace`。這是離線組合，沒有正式 LINE 或電信入口。

|入口與呼叫端|實際寫入、讀取與拒絕條件|接續決策|
|---|---|---|
|`/v1/journeys/{work_id}/{action}` → `services/application/journey.py:Journey.__call__` → `channels.py:apply`|同店 RUNNING Work 連 OPEN Case，`FOR UPDATE OF c`。寫入以 actor、dev.journey.action、Idempotency-Key 查 request_hash 與 response_snapshot，同鍵異內容拒絕。伺服器用 `runtime.py:identity` 綁 DIRECT 合成 Subject。text、call、book 先驗 current_view。text、call、end、complain 以 `work_repository.append_work_event` 記 journey.*，correlation_id 為 Case ID。|保留可重播 fixture。正式入口由渠道驗簽後取帳號與主體，不接受訊息自報的身分或同意。|
|text → `services/conversations/inbound.py:receive_inbound_message`|offline.direct／MOCK，channel_identity_id 作 connector_account_id。校驗 receipt 和雜湊後由 `db/repository/outbox_inbox_repository.py:record_inbound_event` 鎖查，異內容衝突隔離，PROCESSED 重送回 DUPLICATE，RECEIVED 可續。新收件 resolve 後 mark_inbox_processed，外層 apply 要求 continuation。|收件成功不等於已回覆。另存 Thread 事件及渠道 delivery receipt，跨 producer 的相同業務效果仍須共用 operation key。|
|`services/conversations/durable.py:PersistentIdentityResolver.resolve`，另見 `runtime.require_traveler`|由 Subject 找伺服器提供的 IdentityIds，逐 tenant、link、case、conversation、channel_identity、subject 查最高 revision，須 VERIFIED 且 proof 相符。核 OPEN Case、case_conversation，再投影未取消 order_record 與 work。讀取本身無鎖。append_verified_identity／revoke_identity 先鎖 Case。|保留歷史。UCV-03 補挑戰、時效、撤銷後輸出重驗與錯連拆分。電話、姓名和信箱無法單獨證明同一人。|
|book／complain／refund|book 在 apply 僅檢身分，回 Journey 走 packages.enqueue 或 FulfillmentService.accept_order，帶入 owner 版次的單品接單與組合分流（現行 `book`／`inquire` 已移出 `channels.apply` 與 `Journey`，統一經 `services/application/booking.py:Booking.intake` → `services/application/journey.py:intake`）。complain 經 IntakeAuthority → Complaints.intake，refund 先走 refunds.preview（現行改為 `services/application/refunds.py:Refunds.preview`）。另有 `services/application/booking.py:command`（現行改為 `services/application/booking.py:Booking.__call__`）的批准流程。|沿用訂單及原付款途徑，不能由語音 tool 另送。Complaint 有獨立結案條件，預覽、Credit 或補償均不證明退款或客訴結案。|
|POST `/v1/conversations/inbound` → create_dev_application 內 inbound_event（現行經 `create_application` 注入） → `services/workbench/{service,repository}.py:process_inbound_event` → `services/execution/engine.py:process_inbound_event`|必填 task_id、event_id、source_event_id、producer、outcome、now。執行結果經短交易對帳，HTTP 202 僅代表接受。|保留結果 webhook，遷移命名時維持相容路由。不可在此直接灌入旅客文字或當成第二個訊息消費者。|

### 回覆和執行的競爭點

1. `durable.apply_handoff` 用 read_handoff_state 鎖 Case 並讀 Case outbox 的 Conversation.TAKEOVER／RETURN ID。核 HUMAN／AI_AGENT 和 actor_id，經 `handoff.py:apply_event` 判定，僅 APPLIED 呼叫 `case_repository.take_over_ownership(expected_owner_revision=...)`。同交易寫 REPLY（work_id 空）、EXECUTION（指定 Work）和 Case outbox 1.0。交還另見 resume_after_return。兩個 scope 現在共用版次，尚缺可獨立到期的 Thread lease。
2. `durable.queue_customer_reply` 鎖同一 Case，經 decide_output、`outbound.py:prepare_reply` 與 read_order_terms 重驗後才追加 Conversation.CustomerReplyRequested，resource_revision 是控制權版次。這兩個 durable 寫入函式的直接呼叫可在 `tests/db/full_v1_conversations/test_inbound_receipt.py` 找到，未見 Application 接到它們。佇列之後若真人接手，送出端仍須重驗 epoch。不可拿入列作送達證據。
3. 工作台 `services/workbench/repository.py:take_over` → `engine.take_over_work`，組織店走 `db/repository/full_v1/__init__.py:take_over` 寫雙 scope，舊租戶直接更新 Case。取消未送出工作，已送出留待查核。另有 assert_ai_reply_allowed 讀取守門。語音 CONNECTED 有下述第三條寫路。這些路徑不保證都產生 Conversation.TAKEOVER，不能只靠該事件還原接手史。
4. `runtime.tick → WorkbenchService.run_worker_tick → services/execution/worker.py:ExecutionWorker.tick_work`。dispatch_task 核 connector 綁定與 dispatch 前提，短交易 claim、lease／fence、授權消耗、Attempt、work_event 和 execution.dispatch_started，交易外 _call_dispatch，_commit_observation 再驗 fence、記 observation、證據、狀態和 outbox。過時結果留 execution.stale_worker_observation。UNKNOWN 由 reconcile_task 查原操作，外部審核中另追，禁止重換 business key。run_due_schedules 與 `services/ops/recovery.py:RecoveryWorker` 亦須遵守。保留 `services/authorization/service.py:AuthorizationService.consume_authorization_use`、precheck_before_dispatch 及既有 repository，模型參數不能取代 tenant、actor、resource、完整內容、政策、批准和撤回檢查。

### 語音與媒體

- call → `services/voice/service.py:VoiceService.create_session/start_session`，使用 offline 前綴、SIP_TEST、合成 MediaPolicy、無錄音告知。end 核 tenant、Case、session、transport 後 disconnect_session。WEBRTC 為 schema 允許值。兩者都沒有證明正式帳號、SIP trunk、signaling、STT 或錄音保存已連通。
- 服務另提供 record_turn、interrupt_for_correction、create_playback、set_playback_status。沿 `db/repository/voice_repository.py:lock_session_and_case` 先 Case 後 session，寫入 FOR UPDATE，唯讀可 FOR SHARE。比對 session.case_owner_revision、Case.owner_revision 和 demand_revision。interrupt_for_new_demand 使舊需求失效，start_playback 以 playback_allowed 再判。保留 `services/voice/booking.py:booking_confirmation` 與 verify_consent 的交易檢核，錄音許可不可代用。
- request_transfer → create_transfer_from_active，apply_transfer_result → _transfer_result → set_transfer_status。重放未改變即回原結果。FAILED 走 `transfer_followup.py:retain_followup`。CONNECTED 僅 can_transfer_case 時直接改 Case 為 HUMAN_MERCHANT，另發 VoiceTransferConnected（VoiceTransfer、sequence 1、schema 1、session 關聯），區分 TRANSFERRED 和 SKIPPED_OWNER_CHANGED。此 actor 與文字 HUMAN 不同，需保留原 provider receipt 並映射已驗真人，禁止接通後再執行一次 takeover。
- issue_resume_challenge／resume_session → resume_with_challenge，保留原案與查核紀錄。receive_asynchronous_media 只收非同步附件。create_payment_link_handoff 只交接付款連結。轉錄、錄音、存取許可、付款結果各自留證。

## 資料責任與鎖

以下對照 `db/migrations/*.up.sql`。T 代表 tenant_id，未另列的業務列主鍵為 (T,id)，關聯均須帶 T。事件附 schema_version、關聯與因果欄位時沿用其語意，不能以各表的 sequence 推導全渠道時序。

|遷移|表、鍵與權威|隔離、併發及限制|
|---|---|---|
|0001_tenancy_and_core_case|tenant(id) 是根。case_record 另唯一 (T,id,revision)，revision、demand_revision、owner_revision 分開。case_conversation 主鍵 (T,case_id,conversation_id)，只外鍵到 Case。complaint 有自己的 revision 和 Case 外鍵。|三個業務表強制 tenant RLS。conversation_id 單獨不唯一，也沒有 Thread 主檔。get_case 可鎖列，take_over_ownership 遞增 owner_revision，預期值是選填，呼叫端不能假設一律有 CAS。|
|0005_idempotency_outbox_inbox|idempotency_key_record 主鍵 (T,actor_id,operation,idempotency_key)。outbox_event 唯一 (T,aggregate_type,aggregate_id,sequence)。inbox_event 唯一 (T,connector_account_id,environment,producer,source_event_id)，NULL 視同值。inbox_event_conflict 以 (T,inbox_event_id) 指原件。|四表 FORCE RLS，app.tenant_id 限讀寫。既有 inbox 列 FOR UPDATE。outbox 觸發器限制改寫，mark_outbox_published 只記發布。append_next_outbox_event 和 work_repository.append_work_event 各取 MAX+1，缺共同父鎖時須處理唯一衝突並重試交易。Work 狀態更新另以 revision 比對遞增。|
|0006_voice_multimedia_handoff|voice_session → Case，唯一 (T,transport,provider_session_ref)。voice_turn 唯一 (T,session_id,turn_no)。turn、voice_playback、voice_transfer、voice_resume_challenge、voice_payment_handoff 皆指 session，付款交接另指 order_record。asynchronous_media_intake → Case，唯一 (T,producer_ref,source_event_id)。|七表強制 tenant RLS。turn／playback 保存需求版次，session 保存接手快照。鎖序見上，不能用 session_id 取代身分或控制權。|
|0014_full_v1 組織|operating_organization(id) ← tenant.organization_id。store_membership 主鍵 (T,actor_id,login_role,granted_at)。|組織根未套同一租戶策略。membership 和 tenant 強制 RLS。own_membership 比對 session_user、app.actor_id、租戶、授予期間和撤銷。visible_store 保留無組織且無 actor 的舊上下文。fv1_store_guard 對列舉舊表加 restrictive 可見店限制。|
|0014 身分與來源|source_account → tenant。source_version、identity_link、supply_item 主鍵 (T,id,revision)，以 previous 自指前版。來源另唯一 (T,account_id,external_ref,purpose,revision)。identity_link → case_conversation 三元鍵，前版綁 channel_identity_id、subject_id。ownership 唯一 (T,case_id,work_id,scope,owner_revision)，NULL 視同值，指 Case 與同案 Work。|新業務表 FORCE RLS、store_scope。版本鏈保留歷史，ownership 無獨立 lease 到期欄。supply_item 綁同案 Work、quote_snapshot、來源版本和同 Work completion_evidence。|
|0014 操作|notification_condition 唯一 (T,business_key) 及 (T,work_id,completion_contract_version,condition_id)，綁 Work 契約與證據。operation_schedule 主鍵 (T,task_id)，對應同 Work execution_task 與來源版本。capability_evidence 主鍵 (T,account_id,operation,environment,contract_version,checked_at)，指 source_account。|store_scope 加上能力表 matching_environment。逐帳號操作分驗 support、authorization_state、merchant_consent、operational_availability 和 production_enabled。沒有正式帳號的同版證據就維持待證實。|

## 切換與相容

UCV-02～07 由同一寫入者擴充上述 repository。先回填可驗證的關聯，無證明者隔離，再影子比對事件、owner 與 operation receipt，禁止雙送。保留 `services/conversations/identity_resolution.py:IdentityResolver` 的記憶體測試及 `connectors/mocks/channels.py:MessagingMock` 的 read／send／transfer／receipt。它們無跨程序權威，正式路由不得選用。UCV-08／10 把轉接、工作台、文字的獨立改權入口收斂到同一控制權交易，保留各自未送取消、接通證據和查核。UCV-12 按店與渠道切換，確認舊 caller 歸零、歷史可讀、競態及回退演練通過後才停用直寫。錯誤時停新流量、排空在途、依原鍵對帳，再切回相容讀寫版本。此卡不刪入口或資料。
