"""Travel 跨渠道收據離線檢查。python3 scripts/verify_travel_voice.py MERGE_SHA rows.json

VOICE-E2E-TRAVEL-01 合併後以實際 merge SHA 收證。沿用 full_v1_evidence 的
JSON 陣列與 pytest -v 收據。12 列 expected 取 UCV 矩陣，另七列 id 與
expected 均填原卡驗收鍵。每列一份 JSON，清單與收據都填 project、
tenant_id、run_id、environment、data_source、entry、case、id、candidate_sha。
project 固定 travel-ai-platform。整批使用同一隔離 tenant、環境與版本。
supplier_test / production 搭配 real_provider，simulation 搭配 fixture。
欄位採白名單，不接受未定義的來源聲明。收據另填 refs（各鍵為去識別的非空證據識別碼，見 REQUIRED_REFS）。
release_matrix 的 refs.v1、refs.ucv 分別填與主清單同目錄的相對檔名。
兩份 JSON 陣列依 full_v1_evidence 契約列出 60 筆 V1 與 12 筆 UCV，與七項主驗收合併稽核。
UCV 須沿用本次旅程清單列與原收據。V1 實測申報沿用旅程環境與來源，047、060
依共用實機規則，059 須有供應商範圍與四項操作。模擬旅程也不可免除上述外證欄位。
V1 可用共用 CI 原始日誌或 JSON 收據，明列的 project、tenant_id、id、case
須相符。JSON 收據採 BINDING、log、original_log_sha256 與共用外證欄位。
UCV 收據另填 thread_id、case_id、operation_ref 及 events，事件欄位見
EVENT_FIELDS。原操作查回沿用相同 operation_ref。語音事件另填 media_source。
UCV-AT-001 依主線 sequence 核對 LINE INBOUND_MESSAGE 的已確認需求、來電
TRANSCRIPT 與 AI_RESPONSE，陣列可亂序。欄位見 CONTINUATION_FIELDS。兩筆來源
各附 identity_link，為 read_at 時服務端重查的 session_grant、最新 IdentityLink 與
challenge 去識別投影。latest_events 依序列本次採用的兩個來源 ID，used_demand_ref
沿用確認時的去識別需求引用，asked_again 為是否重問已確認資料的負例觀察。
UCV-AT-002 各指定一個 phone 事件的 phone_quote 和 line 事件的 line_query。
line_query.quote_event_id 指向該電話 event_id，events 陣列可亂序。兩者均填
QUOTE_FIELDS，沿用所在事件的租戶及案件。proposal_id、source_id、citation
只存去識別代碼。proposal_revision 為正整數，expires_at 為含時區的 RFC3339，
金額為最小單位十進位整數字串，幣別為三碼大寫，精度與來源版本均須保留。
UCV-AT-003 依 RESCHEDULE_FIELDS 順序及 Thread sequence 摘錄改期後一次成功訂位。
Proposal、Binding 與 ToolResult 1.1 採攤平摘要，租戶與環境沿用收據，resource 選 Case。
新增識別碼及 refs 用 UUIDv4 代碼，service_date_ref 為同一旅程內日期的穩定代碼。
date_change.invalidated 記錄被取代的電話回合及舊 booking_confirmation 重驗回傳 null。
read_offer 以 event_id 連到新報價的 price_read_ref，價格可相同。accepted 與 result
為同一操作的受理及派送結果，booking_calls 與 orders_created 為 worker_log 所涵蓋
本旅程所有 business_key 的派送及建單總數。分類名稱只用於收證，不收逐字稿。
UCV-AT-004 對 PHONE、EMAIL 各列一組 contact_match 與 identity_resolution。
兩者共用 Subject、conversation、channel_identity、challenge、工作階段與來源。
兩組獨立取樣，refs 各鍵、工作階段與新增識別碼均用不同的隨機 UUIDv4 代碼，
不存聯絡值或其直接雜湊。contact_ref 與
matched_contact_ref 表示同次比對的相等代碼。source_event_id 對來源 event_id，
判決 event_id 對 refs.phone_decision 或 refs.email_decision，negative_result_ref
對 refs.negative_result。依 IdentityChallenge 1.1 摘錄 ISSUED 且無驗證憑證的情境，
Receipt 必須 CREATED 且無 continuation。denials 按 require_identity_access
各私有類別記錄 IdentityLinkDenied。另列合併與實際揭露結果，均須為 false。
事件分類及結果摘要僅供離線收證，不含原文、訂單內容或內部備註。
UCV-AT-005 依 TAKEOVER_FIELDS 順序摘錄同次轉接，sequence 為旅程順序。
response_started 保存 AI 原始版本，transfer_result 保存閘道接通結果。
文字 INBOX CLAIM 摘錄 Thread 經 REQUEST、QUEUE 後的租約，TAKEOVER 為 Case 接手。
owner_epoch 為閘道版本，reply_owner_epoch 為 Thread 版本，owner_revision 為 Case 版本。
晚到音訊與寫入各保留原版本及閘道回傳 current_owner_epoch。worker_log_ref 對應
整段旅程的派送紀錄，worker_snapshot 以事件、回覆及工具呼叫鍵對回拒絕結果，reply_calls、operation_calls 為該舊回覆及其所有寫入鍵
截至各次拒絕的累計外送次數。operation_receipt_ref 指查核紀錄，不表示已執行。
UCV-AT-006 使用三筆去識別摘要，依 Thread sequence 判序。event_type 在此標示
語音 TOOL_RECEIPT、同一通話 DISCONNECTED 快照與文字 receipt.lookup。
受理與查回均攤平 ToolResult 1.1 的原操作欄位，租戶引用沿用事件 tenant_id。
受理 event_id 即原 receipt.id、task.id 和 refs.operation_receipt。文字列以
original_receipt_ref 查回它，另列查核結果 result_receipt_ref 與 evidence_ref。
worker_log_ref 對 refs.worker_log。booking_calls、refund_calls 為該紀錄中
本旅程所有鍵的累計實際派送次數，
不含唯讀 RECONCILE。UNKNOWN 仍待查核，不能作為已查明結果。
UCV-AT-007 在 events 各放一列 TRANSFER_FIELDS 所列的電話證據，順序不限。
四列共用轉接 transfer_id、channel_session_id 與接通後的閘道 owner_epoch。
transfer_result 為供應商及案件鎖內前後快照，provider_result_ref 對 refs.provider_receipt。
VoiceTransferConnected 是 outbox v1 攤平欄位，aggregate_id 對本地 transfer_id，
correlation_id 對通話。owner_revision 為判定前版本，case_owner_revision 為建話版本。
HUMAN_RESPONSE 依 shared/validation.py 的 _project_thread，對客事件的 EMPLOYEE
對應 Thread 租約 owner，與 Case 的 HUMAN_MERCHANT（可為 transfer:<id>）分開。
OwnerLease 為 thread-scope.schema.json 1.1 的去識別快照，event_type 在此亦作收據分類。
兩列的 connected_event_id、判定後 owner_revision、通話及轉接均為收據關聯欄位。
reply_owner_epoch 取自 Thread 事件與租約各自的 owner_epoch，與閘道版本分開。
租約列以 event_id 引用快照，owner_id、handoff_attempt_ref、accepted_evidence_ref、
connected_evidence_ref 為同租戶引用，轉接與接通憑證分別映射至 transfer_id 和
provider_result_ref。以真人活動當下 checked_at 核對 expires_at。HUMAN_ACTIVE
表示當時 AI 無回覆權，實際通話、真人活動來源及禁言效果仍待母卡實測。
UCV-AT-008 依 HANDBACK_FIELDS 各列一筆去識別摘要。sequence 是同次交還的
稽核先後序號，不混用不同系統的原生流水號。共用本地 transfer_id、媒體連線、
租戶及 Thread。owner_epoch 是閘道版本，reply_owner_epoch 是 Thread 租約版本。
CLAIM 摘錄 PBX 接手憑證、租約 expires_at 及先前 AI 租約的 prior_ai_ref。
RETURN、RESUME 的 checked_at 取自租約檢查時間。真人期間各取一筆
HUMAN_RESPONSE、source_change 與 open_work 作為重讀對照。RETURN 進入
AI_RESUME_PENDING。依 ownership.read_resume_evidence 順序記錄五筆讀取，
event_id 即各讀取憑證的同租戶 ID，對應 RESUME 的五個 *_read。摘錄
AgentContext 1.1 的 latest_events、binding.identity_grant、binding.work、
work_revision、receipts 及來源變更證據，不存原文。RESUME 取得 AI_ACTIVE
後，閘道 human_owner_released 的 refreshed_state_ref 必須指向 RESUME。
UCV-AT-009 各取一筆 TRANSCRIPT 來源與 timeline_projection 收據，順序不限。
後者 event_id 對 refs.negative_result，transcript_event_id 對來源 event_id。
兩筆均摘錄同一版事件與同一通話，sequence 等於 aggregate_version。
event_id、channel_session_id、content_ref 與 viewer_id 用同租戶 UUIDv4 代碼。
viewer 只摘錄本次有效權限，restricted 表示可見性集合包含 restricted。
recording_access 只摘錄同事件錄音的狀態與政策、同意有效性，audio 保留投影的
拒絕結果及空 audio_ref。不得附逐字稿、音檔、播放連結或原始同意資料。
UCV-AT-010 文字、語音各一筆 knowledge。scope 摘錄 ServerRetrievalScope，
mapping 摘錄同一 KnowledgeResult 1.1 引文的 DatasetMapping，兩者將 store.id
攤平為 store_id。各引用沿用所屬 tenant_id，只能在確認同租戶後投影。
policy_ref 表示同一政策問題，與 store_id、source_id、citation、evidence_ref、
account_id 一律使用穩定的去識別 UUIDv4 代碼。不收問題、片段、標籤或網址。
文字事件另附 transaction，記錄 availability 的知識拒答、零次檢索與正式查詢路由，
api_log_ref 對 refs.api_log。read_offer、read_inventory 各摘錄成功 Reading 的
SourceRef 1.0，保留來源、帳號、版本、用途及觀測時間，不附交易內容。
UCV-AT-011 每份收據追蹤一個已驗證來源。verified_ingress 的 event_id 是各次
投遞紀錄 ID，須有一次 CREATED 及至少一次 DUPLICATE，均為 commit 後 ACK。
依 ADR 0007，租戶、環境沿用本列，SOURCE_FIELDS 取自相同 inbox capture，
canonical_event_id 指向唯一 INBOUND_MESSAGE.event_id。另一渠道的
cross_channel_replay 摘錄 conversation_repository.replay 讀回的 ID、sequence
與原操作查核資料，不把另一個 provider 帳號的訊息當作重送。TOOL_RECEIPT
沿用 006 原收據 ID 約定，operation_calls、reply_calls 是 refs.worker_log
對本旅程所有鍵的業務與回覆實際派送總次數。AI_RESPONSE 以原操作為因，
兩筆 Conversation.DeliveryAttempt* 取 submit_customer_reply 的 outbox 摘要，
共用回覆、嘗試與關聯 ID。Recorded 的 provider_message_id 對 refs.provider_receipt，
只收已送達的正例。各類必填欄位見 REPLAY_FIELDS，順序不限。
UCV-AT-012 以主租戶的兩筆事件各附一份 read_access，resource_type 分別為
Thread、dataset。兩筆 target_tenant_ref 用同一去識別租戶代碼，與主 tenant_id
沿用相同代碼空間。resource_ref 各指向一個目標資源，event_id 分別對
refs.thread_denial、refs.dataset_denial，negative_result_ref 對 refs.negative_result。
上述目標、資源與結果引用使用各自獨立的 UUIDv4。read_access 沿用收據版本、
環境、執行與主租戶，記錄拒絕結果及實際洩漏筆數，不附其他租戶資料。
real_channels 另填 channel_operations，恰含 operations 陣列與 ota。每筆 operations 依
CHANNEL_FIELDS 摘錄一次操作，租戶、環境、run_id、候選 SHA 與 data_source 均同外層收據。
source 為 line、web、email、pms、notification、payment 或 ota。scenario 見
CHANNEL_SCENARIOS，八種必備情境為 quote（報價）、book（訂位）、reschedule（改期）、
cancel（取消）、refund_lookup（退款查核）、revoked（撤權）、rate_limited（限流）、
partial（部分成功）。refund 為退款查核所連的原退款，notify 為一般通知，兩者不計入必備情境。
各來源、各情境至少一筆，不須全組合，同一來源與情境不得重複。operation 沿用 agent.py 的
操作與查詢工具名稱，通知沿用 fulfillment 的 notification.send，各來源可填的操作見
CHANNEL_OPERATIONS，不支援的組合不得填列。source_ref 對 refs 的同名來源。
authorization 為派送前重查的帳號授權，來源、帳號與操作須同該筆操作，evidence_ref 對
refs.authorization，state 沿用 AuthorizationState，未撤權時 revoked_at 填 null。
result 沿用 connectors/types.py 的 OperationResult 欄位，不收 data、message、
source_revision、next_check_at，無值的 external_reference、compensation_ref 填 null。
partial 的 result 依 policy 的 PARTIAL 彙整，恰含 status、completed、incomplete，
各項填 item_ref 與自己的 result，已完成為 SUCCEEDED，未完成為終態 FAILED，皆不可為空。
dispatch_count 為該筆操作實際送出的寫入次數，報價與退款查核唯讀，固定為 0。撤權為 0，
結果碼 AUTHORIZATION_REVOKED，同一授權在撤權時間後不得另有其他操作結果。限流可為 0 或 1，
結果碼 RATE_LIMITED 且 NOT_APPLIED。其餘為 1。原退款可為 PENDING 或 UNKNOWN，但須有
退款查核取得終態。退款查核以 original_receipt_ref 連原退款的 receipt_ref，沿用其
business_key 與 request_hash。除此之外每個業務鍵只能列一筆，報價無鍵與雜湊，均填 null。
ota 適用時填 applicable=true、authorization_ref、receipt_ref，並另列 OTA 操作，其授權
evidence_ref 與 source_ref 分別對這兩個引用。不適用時填 applicable=false 與 reason_ref，
不得附 OTA 操作。refs 與新增識別碼均為各自獨立的 UUIDv4 去識別代碼，只有帳號、同一來源、
帳號與操作的授權，以及同一業務鍵內的外部引用與查核憑證可重複。此處不證明真實渠道已實測。
native_voice_media 另填 phone_source、webrtc_source 與 media_scenarios 陣列。phone、webrtc 各自列齊
MEDIA_SCENARIOS 的九種情境各一筆，不能互相代替：dialogue（持續對話）、barge_in（插話改口）、
tool_result（工具回傳）、reconnect（斷線查回）、transfer_no_agent（轉接無人）、transfer_connected
（真人接通）、handback（交還）、recording（錄音告知、同意、拒聽與撤回）、permission（撤權後拒絕）。
每筆恰含 MEDIA_FIELDS，租戶、環境、run_id、候選 SHA 與 data_source 同外層收據，gateway_sha 對
refs.gateway_sha，source_ref 對 refs 的同名來源，evidence_ref 對 MEDIA_EVIDENCE 所列引用，未列者
對 source_ref。catalog_id 固定 travel，media_source 同外層該來源。transport 沿用 TransportKind，
verification_tier 沿用 VerificationTier，實測申報只收 REAL_MEDIA_CARRIER，模擬不得填此值。
authorization 摘錄 GatewayStore 每次操作前重查的 session_grant 與最新 IdentityLink。permission 填
REVOKED 及不晚於查核的 revoked_at，其餘填 VERIFIED 與 null。同一授權撤銷後不得再有其他情境事件。
events 以 MEDIA_SCENARIOS 的步驟名稱為鍵，各步恰含所列欄位。kind 為正式事件或判定名稱，取自
閘道媒體事件、callback、回覆租約事件、錄音決定、改口續接理由 CORRECTED，或 timeline_projection。
步驟依表列順序發生，只有 PBX CLAIM 可早於或晚於接通，但須在振鈴之後。owner_epoch 為閘道版本，
reply_owner_epoch 為 Thread 回覆租約版本。generation 只在續接後加一。
插話取 barge_in_truncated，改口後需求版本加一，回覆不得沿用被中斷的 response_id。
tool_result 取唯讀工具，turn_id 為回傳的 evidence_refs。寫入收據由 reconnect 核對，status 為工具
結果，outcome 依閘道對照。write_dispatch_count 為該通會話所有業務鍵的寫入 DISPATCH 總次數，斷線時
與查回後均為 1。查回以 receipt.lookup 對回 original_receipt_ref、task_id、業務鍵與雜湊，須取得終態。
原收據已是終態時讀回同一筆，仍未決時可為同一操作的新查核收據。permission 的次數僅計該次拒絕。
transfer_id 為閘道轉接，local_transfer_id 為本地轉接，兩者不可混用。轉接無人只收閘道的
FAILED_NO_AGENT，並保留後續聯絡。交還須沿用同來源該次接通的會話、轉接、接通憑證、真人及原 AI，
同時填 RETURN、RESUME 與 human_owner_released。重讀五類資料的細節由 UCV-AT-008 核對。
錄音沿用同一 consent_id，順序為告知、同意、錄音中拒絕無權限人員播放、撤回及撤回後查無錄音。
target_queue、notice_ref 為 travel: 加 UUIDv4 代碼，可重複使用。refs 除 gateway_sha 外，與新增識別碼
均為各自獨立的 UUIDv4。僅會話、Thread、Case、Subject、授權及真人與 AI 代碼可在歸屬相同時重複。
不收音訊、逐字稿、電話號碼、播放連結或核身碼。此處不證明真實語音已實測。
ragflow_measurements 另填 holdout_report、ragflow_drills 與 adoption_review。holdout_ref、image_digest_ref 分別對應
refs.holdout、refs.image_digest，兩者為不同的證據識別碼。其餘欄位從
scripts/ragflow_holdout.py 的 evaluate_holdout 報告原樣摘錄 schema_version、
data_source、coverage、thresholds、gate，以及完整 isolation_metrics。
retrieval_metrics 恰含 mrr、recall_at_k、precision_at_k、ndcg_at_k，三項截點須相同。
coverage 的 language、document_type 為完整查詢的標註筆數，沿用計分器的 LANGUAGES 與
DOCUMENT_TYPES，各至少兩種，且各自合計等於 complete_queries。
answer_metrics 恰含 citation_correctness、abstention、conflict_detection，三類分母合計
等於完整查詢數，拒答與衝突樣本均不可為零。telemetry_metrics 恰含 query_latency_ms、
cost_per_1k_queries、index_update_lag_ms、resources，更新延遲須有樣本，資源三項均須有值。
thresholds 為計分時採用的門檻，逐項以摘錄的對應指標重算比對，未達者為 threshold_failed_*，
摘錄沒有該截點者為 unverified_threshold_*。THRESHOLD_METRICS 所列十項各須有明確決定，
缺者列為 pending_threshold_*，工具不代填數值。資源用量與 p50 沒有對應門檻，由採用審查判斷。
refs 的 quality、latency、cost、isolation 由 holdout_measurement_ref 依項目名稱與
整份摘錄計算，僅供核對內容一致性。成本按其獨立查詢量計算。observations_run_id 對應收據 run_id，標註集 ID
須去識別。只收完整且通過的非空樣本。實測申報須人工標註與固定版引擎紀錄，
模擬沿用合成報告的兩個 synthetic 來源及 null 觀測版本與摘要。
ragflow_drills 恰含 RAGFLOW_DRILLS 四項各一筆：update（更新）、withdrawal（撤回）、outage（故障降級）、
restore（備份復原）。每筆恰含 DRILL_FIELDS，綁定同外層收據，evidence_ref 對 refs 的同名引用，
result 只有 passed 算達成，checked_count 為該次演練實際核對的查詢數。observed 依
docs/operations/ragflow.md 第 2 節與第 5 節：update 填 previous_revision、current_revision、
cited_revision 與 superseded_hits，版次沿用引用鍵的整數 revision，須引用較新的版本且舊版命中為零。withdrawal 填 withdrawn_hits，
須為零。outage 填 status=UNKNOWN 與 fallback_used=false。restore 填 expected_documents、
restored_documents 與 cross_tenant_hits，文件數須相符且跨租戶命中為零。
adoption_review 恰含 ADOPTION_REVIEW_FIELDS，綁定同上，evidence_ref 對 refs.adoption_review，reviewer 填
UUIDv4 去識別代碼。conclusion 只有審查者確實核准採用時才填 accepted，須完全相同。缺件、退回、
附條件核准或其他文字一律列為 pending_adoption_review。四項演練與採用審查的 refs 均為各自獨立的 UUIDv4，
不得與其他引用相同。此處不執行演練，也不代替採用決定。
design_and_devices 另填 design_review 與 device_operations 陣列。design_review 恰含 DESIGN_REVIEW_FIELDS，
租戶、環境、run_id、候選 SHA 與 data_source 同外層收據，review_ref、journeys_ref 分別對
refs.design_review、refs.journeys，receipt 為設計交付清單。清單的基準、欄位與規則沿用
docs/ux/unified-conversation/validate_design_receipt.py，須逐項列齊 UI-01～23 與 J-01～16，各為
covered 與 reviewed，整體為 complete 與 reviewed。source_commit 是設計所依規格的來源提交，不必等於
候選 SHA，審查對象由 design_review 的 candidate_sha 綁定。reviewer 填 UUIDv4 去識別代碼。
review.conclusion 只有審查者確實核准時才填 accepted，須完全相同。退回、附條件核准或其他文字
一律列為 unaccepted_design，條件解除並重新審查後才可改填。synthetic 在模擬收據填 true，
實測申報填 false。本機匯出檔以本儲存庫根目錄為準，外部連結不連線查核。
device_operations 恰含 DEVICE_OPERATIONS 的五項各一筆：mobile（手機）、keyboard（鍵盤）、focus（焦點
可見與返回）、zoom（縮放）、no_audio（無音訊）。每筆恰含 DEVICE_FIELDS，綁定同上，evidence_ref 對 refs
的同名引用，result 沿用 full_v1_evidence 的 STATUSES，只有 passed 算達成。external_evidence 填
DEVICE_OPERATIONS 所列代碼，取自 V1-AT-047、060 共用的 DEVICE_EVIDENCE，焦點以實體鍵盤操作取證。
實測申報的 device_environment 與 device_source 沿用該兩項的 DEVICE_ENVIRONMENTS 與實機來源規則，
模擬分別只收 simulation 與 fixture。refs 為各自獨立的 UUIDv4。此處不證明設計審查或實機操作已完成，
也不代替 V1-AT-047、060 的逐列收據。
operational_acceptance_sha 另填 component_versions，REQUIRED_REFS 所列元件各一筆，恰含 COMPONENT_FIELDS，
綁定同外層收據，evidence_ref 對 refs 的同名引用。migration、db 的 version 須為候選提交的最新 migration，
media 為固定 Gateway SHA 並與 native_voice_media 相同，ragflow 為候選提交 engine-pin.json 的映像摘要，
model、provider、runtime 須為含數字的固定版本，不收 latest 等浮動名稱。其餘 version 須為候選 SHA。
migration 與 RAGFlow 的預期版本依 MERGE_SHA 從本機 Git 唯讀取得，讀不到就停止，不改讀工具的工作樹。
驗收矩陣與檢查規則沿用工具版本。報告的 tool_sha 為工具工作樹的 HEAD，tool_dirty 表示該工作樹有未提交的
修改，包含未追蹤且未忽略的檔案。
release_matrix 另填 release_items，RELEASE_ITEMS 的 F01～F12、旅行社與五類服務、UCV-11 的 12 項故障情境
（依任務文件的編號）及四項負向結果各一筆，evidence_ref 對所屬群組的 refs，receipt_ref 逐列獨立。layer 區分
未執行、模擬、DB、供應商測試與正式使用，須等於收據 environment 才算達成。四項負向結果為跨渠道單案、
單一提交、真人接手不競爭與租戶隔離。每列 checked_count 為實際核對數，violation_count 須為零。
canary_recovery 另填 rollout_steps，ROLLOUT_STEPS 每步一筆，依該表順序發生，一份收據只收一個租戶渠道。
approval_ref 均對 refs.approval，observed 恰為該步的必要觀察。stop_writes 填 rejected_operations 與
dispatched_operations，分別為停寫生效後實際送出並被拒的新操作數，須為正整數，以及同一段時間仍送達供應商的
新操作數，須為零。兩者都不含停寫前已受理的操作，其原鍵查核結果填在 reconciliation。rollback 只收可回退的
結果，須向前修復者不算完成回退演練。approval、owner、stop_writes、rollback、reenable 各用新的 policy_version，
沿用較早的版本列為該步的 reused_policy_version。monitoring 沿用 owner 的版本，reconciliation 與 restore
沿用 stop_writes 的版本。此處不核發啟用許可，正式發布仍由人員決定。
任一步的 channel 為 VOICE 時，另從 MERGE_SHA 的 services/voice/gateway_store.py 靜態確認 GatewayStore 的 turn
與 execution 都直接或經 _canary_open 呼叫 canary_open。沒有呼叫、缺檔或無法解析都列為 voice_gate_not_in_candidate，其他渠道不檢查。
不匯入也不執行候選程式。這只證明候選含有開關呼叫，不證明停寫有效，仍須實測停寫及以原鍵查核。
canary_recovery 收據除決策引用外，另填 retirement_decision。KEEP_LEGACY
保留舊入口，不附退役資料。REQUEST_REVIEW 僅申請人工覆核，須在清單列獨立填
deployment_inventory（candidate_sha、tenant_id、environment、assessment_id、
channels 渠道陣列），收據另填 assessment_id 及 snapshots（RetirementEvidence
陣列）。快照沿用收據版本與環境，每列明列租戶、渠道和批次。
範例見 tests/voice_evidence_test.py。不要放個資、音訊或憑證。

0 僅表示實測申報結構齊備，1 缺件或模擬，2 輸入無法解析或讀不到版本。只讀取本機檔案與本機 Git。
無法認證來源、查證識別碼或判定業務結果，所有結果均待原卡獨審與外部驗收。
"""
import argparse
import ast
import hashlib
import importlib.util
import json
import math
import os
import re
import subprocess
import sys
from dataclasses import dataclass, fields
from datetime import datetime
from functools import lru_cache
from pathlib import Path

if __package__:
    from . import full_v1_evidence as shared
else:
    import full_v1_evidence as shared
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from connectors.types import AuthorizationState, Failed, Pending, SideEffectDisposition, Succeeded, Unknown
from scripts.ragflow_holdout import (
    DOCUMENT_TYPES,
    LANGUAGES,
    RESOURCE_REQUIRED_FIELDS,
    SCHEMA_VERSION as HOLDOUT_SCHEMA_VERSION,
    THRESHOLD_METRICS,
    percentile_linear,
    threshold_checks,
    validate_thresholds,
)
from services.source_context.model import STATIC
from services.ops.retirement import RetirementEvidence, assess_retirement_inventory
from specs.full_v1.shared.thread_scope import PROPOSAL_TOOL_BY_OPERATION


def load_design_validator():
    # 所在目錄名稱含連字號，不能以一般 import 載入。dataclass 需先登記於 sys.modules。
    path = shared.ROOT / "docs/ux/unified-conversation/validate_design_receipt.py"
    spec = importlib.util.spec_from_file_location("validate_design_receipt", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


design = load_design_validator()


def git_query(*args):
    """唯讀查詢工具所在的 Git 庫，不受呼叫端 Git 環境與 replace ref 影響，不寫索引，也不連線補抓物件。"""
    env = {key: value for key, value in os.environ.items()
           if key not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")}
    result = subprocess.run(
        ["git", "--no-optional-locks", "--no-replace-objects", "-C", str(shared.ROOT), *args],
        env={**env, "GIT_ALLOW_PROTOCOL": ""}, capture_output=True, check=False)
    if result.returncode:
        raise ValueError(result.stderr.decode(errors="replace").strip() or f"git {args[0]} 失敗")
    return result.stdout


ENGINE_PIN_PATH = "deploy/ragflow/engine-pin.json"


@dataclass(frozen=True)
class CandidateBaseline:
    migration: str
    engine_release: str
    engine_image_digest: str


@lru_cache(maxsize=None)
def candidate_baseline(sha):
    """由候選提交取得預期版本。同一 SHA 的內容不變，故可快取。任何一項讀不到都停止。"""
    try:
        if git_query("cat-file", "-t", sha).strip() != b"commit":
            raise ValueError("此 SHA 不是提交")
        names = git_query("ls-tree", "-z", "--name-only", "--full-tree", sha, "db/migrations/").decode().split("\0")
        migrations = [Path(name).name.removesuffix(".up.sql") for name in names if name.endswith(".up.sql")]
        if not migrations:
            raise ValueError("db/migrations 沒有 .up.sql")
        pin = shared.parse_evidence_json(git_query("cat-file", "blob", f"{sha}:{ENGINE_PIN_PATH}"))
        try:
            release, digest = pin["release"], pin["primary_image"]["digest"]
        except (KeyError, TypeError):
            raise ValueError(f"{ENGINE_PIN_PATH} 缺少 release 或 primary_image.digest") from None
        if (not shared.present(release) or not isinstance(digest, str)
                or not re.fullmatch("sha256:[0-9a-f]{64}", digest)):
            raise ValueError(f"{ENGINE_PIN_PATH} 的 release 或 primary_image.digest 格式不符")
    except ValueError as exc:
        raise ValueError(f"無法讀取候選提交 {sha} 的版本基準：{exc}") from exc
    return CandidateBaseline(max(migrations), release, digest)


def tool_state():
    """回傳工具工作樹的 HEAD 與是否有未提交修改。工具不在工作樹根目錄時，HEAD 不能代表工具版本。"""
    try:
        top, sha = git_query("rev-parse", "--show-toplevel", "HEAD").decode().splitlines()
        if Path(top).resolve() != shared.ROOT.resolve():
            raise ValueError(f"{shared.ROOT} 不是 Git 工作樹的根目錄")
        return {"tool_sha": sha, "tool_dirty": bool(git_query("status", "--porcelain", "--untracked-files=normal"))}
    except ValueError as exc:
        raise ValueError(f"無法取得工具版本：{exc}") from exc


REQUIRED_REFS = {
    "operational_acceptance_sha": ("migration", "db", "api", "worker", "ui", "channel_event", "model", "provider",
                                   "media", "ragflow", "operation_receipt", "ci", "runtime", "negative_result"),
    "real_channels": ("authorization", "line", "web", "email", "pms", "notification", "payment"),
    "native_voice_media": ("gateway_sha", "travel_api", "webrtc", "phone", "handoff", "consent"),
    "ragflow_measurements": ("image_digest", "holdout", "quality", "latency", "cost", "isolation",
                             "update", "withdrawal", "outage", "restore", "adoption_review"),
    "design_and_devices": ("design_review", "journeys", "mobile", "keyboard", "focus", "zoom", "no_audio"),
    "release_matrix": ("features", "services", "v1", "ucv", "faults", "negative_results"),
    "canary_recovery": ("approval", "monitoring", "owner", "stop_writes", "reconciliation",
                        "rollback", "restore", "reenable", "retirement_decision"),
}
UCV_REFS = ("migration", "api_log", "worker_log", "provider_receipt", "operation_receipt",
            "test_result", "negative_result")
LINKS = ("tenant_id", "thread_id", "case_id", "operation_ref")
EVENT_FIELDS = (*LINKS, "channel", "channel_session_id", "event_id", "owner_epoch")
MEDIA = {"phone": ("pstn", "sip_pbx"), "webrtc": ("webrtc",)}
SOURCES = {"supplier_test": "real_provider", "production": "real_provider",
           "simulation": "fixture"}


BINDING = {"id", "case", "project", "tenant_id", "candidate_sha", "entry", "environment",
           "data_source", *shared.BINDING_FIELDS}
ROW_FIELDS = {*shared.MANIFEST_FIELDS, *BINDING}
RECEIPT_FIELDS = {*BINDING, "log", "refs", "raw_sha256"}


# thread-scope.schema.json 的 Proposal 與 Citation.mapping 跨渠道共同比對欄位，
# 搭配 quote_snapshot 的 total_*。不收原文或渠道專屬的 dataset 設定。
QUOTE_FIELDS = ("proposal_id", "proposal_revision", "total_amount_minor_units",
                "total_currency", "total_currency_scale_ref", "expires_at",
                "source_id", "source_revision", "source_hash", "citation")
QUOTE_ROLES = {"phone": "phone_quote", "line": "line_query"}


def expiry(value):
    # 分開比較小數秒，避免 fromisoformat 截斷微秒後的差異。
    match = re.fullmatch(
        r"([0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2})"
        r"(?:\.([0-9]+))?([Zz]|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])", value)
    if not match:
        return None
    seconds, fraction, zone = match.groups()
    try:
        instant = datetime.fromisoformat(seconds + ("+00:00" if zone.upper() == "Z" else zone))
    except ValueError:
        return None
    return instant, (fraction or "").rstrip("0")


def quote_value(field, value):
    """回傳可比較的欄位值，格式不合用 None 表示。"""
    if field == "proposal_revision":
        return value if type(value) is int and value > 0 else None
    if not shared.present(value):
        return None
    if field == "expires_at":
        return expiry(value)
    if field == "total_amount_minor_units" and not re.fullmatch(r"0|[1-9][0-9]*", value):
        return None
    if field == "total_currency" and not re.fullmatch(r"[A-Z]{3}", value):
        return None
    if field == "total_currency_scale_ref" and len(value) > 100:
        return None
    if field == "source_hash" and not re.fullmatch(r"[0-9a-f]{64}", value):
        return None
    return value


def check_quotes(events):
    issues = []
    snapshots = {}
    for role in QUOTE_ROLES.values():
        event = events.get(role)
        if event is None:
            issues.append("missing_" + role)
            continue
        quote = event[role]
        if not isinstance(quote, dict):
            issues.append("invalid_" + role)
            continue
        allowed = set(QUOTE_FIELDS)
        if role == "line_query":
            allowed.add("quote_event_id")
            link = quote.get("quote_event_id")
            if not shared.present(link) or link != events.get("phone_quote", {}).get("event_id"):
                issues.append("line_query.invalid_quote_event_id")
        if quote.keys() - allowed:
            issues.append(role + ".unexpected_field")
        snapshot = {}
        snapshots[role] = snapshot
        for field in QUOTE_FIELDS:
            if field not in quote:
                issues.append(role + ".missing_" + field)
                continue
            snapshot[field] = quote_value(field, quote[field])
            if snapshot[field] is None:
                issues.append(role + ".invalid_" + field)
    if not issues:
        for field in QUOTE_FIELDS:
            if snapshots["phone_quote"][field] != snapshots["line_query"][field]:
                issues.append("quote." + field + "_mismatch")
    return issues


OPERATION_FIELDS = {"work_id", "task_id", "operation", "business_key", "request_hash",
                    "proposal_id", "proposal_revision"}
BUSINESS_KEY = re.compile(r"[a-z][a-z0-9_.-]*:[A-Za-z0-9_.:-]+")
RECONCILIATION_FIELDS = {
    "TOOL_RECEIPT": {*OPERATION_FIELDS, "status"},
    "DISCONNECTED": {"accepted_event_id"},
    "receipt.lookup": {*OPERATION_FIELDS, "disconnected_event_id", "original_receipt_ref",
                       "result_receipt_ref", "evidence_ref", "status", "attempt_kind",
                       "worker_log_ref", "booking_calls", "refund_calls"},
}


PRICE_FIELDS = {"source_id", "source_revision", "total_currency", "total_currency_scale_ref",
                "total_amount_minor_units"}
BOOKING_FIELDS = {*OPERATION_FIELDS, "work_revision", "quote_id", "quote_revision", "order_id",
                  "confirmation_ref", "decision_id", "target_hash", "proposal_event_id", "status", "evidence_ref"}
RESCHEDULE_SCOPE = {"schema_version", "sequence", "event_type", "subject_id", "resource_id", "purpose",
                    "owner_revision", "demand_revision", "service_date_ref"}
RESCHEDULE_FIELDS = {
    "phone_quote": {"proposal", "confirmation"},
    "date_change": {"quote_event_id", "prior_demand_revision", "prior_service_date_ref", "invalidated"},
    "read_offer": {*PRICE_FIELDS, "change_event_id", "api_log_ref", "purpose_of_read",
                   "account_id", "observed_at", "usage"},
    "line_quote": {"proposal", "confirmation"},
    "accepted": BOOKING_FIELDS,
    "result": {*BOOKING_FIELDS, "worker_log_ref", "booking_calls", "orders_created"},
}


def valid_reschedule_quote(event, spoken):
    quote, proof = event["proposal"], event["confirmation"]
    fields = {*PRICE_FIELDS, "proposal_id", "proposal_revision", "work_id", "work_revision",
              "quote_id", "expires_at", "request_hash", "price_read_ref"}
    if (not knowledge_projection(quote, fields, quote_revision=1)
            or not knowledge_tokens(quote, "proposal_id", "work_id", "quote_id", "price_read_ref", "source_id")
            or not knowledge_revision(quote["source_revision"])
            or not knowledge_revision(quote["total_currency_scale_ref"])
            or len(quote["total_currency_scale_ref"]) > 100
            or any(quote_value(k, quote[k]) is None for k in
                   ("proposal_revision", "expires_at", "total_currency", "total_amount_minor_units"))
            or type(quote["work_revision"]) is not int or quote["work_revision"] < 1
            or not isinstance(quote["request_hash"], str) or not re.fullmatch("[0-9a-f]{64}", quote["request_hash"])):
        return False
    if not isinstance(proof, dict):
        return False
    digest = proof.get("target_hash")
    return (isinstance(digest, str) and re.fullmatch("[0-9a-f]{64}", digest)
            and knowledge_projection(
                proof, ("decision_id", "evidence_ref", "target_hash"), purpose="BOOKING_QUOTE_CONSENT",
                method="VOICE_CONFIRMATION" if spoken else "TEXT_CONFIRMATION", response="EXPLICIT_ACCEPT",
                target_type="QUOTE", target_id=quote["quote_id"], target_revision=quote["quote_revision"],
                confirmation_nonce_id=proof.get("evidence_ref"), **({"readback_hash": digest} if spoken else {}))
            and knowledge_tokens(proof, "decision_id", "evidence_ref"))


def check_reschedule(events, refs):
    missing = ["missing_" + role for role in RESCHEDULE_FIELDS if role not in events]
    if missing:
        return missing
    phone, change, read, line, accepted, result = rows = [events[k] for k in RESCHEDULE_FIELDS]
    sequence = [row["sequence"] for row in rows]
    if (any(type(n) is not int or n < 1 for n in sequence)
            or sequence != sorted(set(sequence)) or phone["channel"] != "phone"
            or change["channel"] != "line" or change["quote_event_id"] != phone["event_id"]
            or read["change_event_id"] != change["event_id"]):
        return ["invalid_reschedule_chain"]
    for row in rows:
        if (row["schema_version"] != "1.1" or row["purpose"] != "BOOK"
                or row["resource_id"] != row["case_id"] or row["subject_id"] != phone["subject_id"]
                or not knowledge_tokens(row, "subject_id", "channel_session_id", "event_id", "service_date_ref")
                or type(row["owner_revision"]) is not int or row["owner_revision"] < 0
                or type(row["owner_epoch"]) is not int or row["owner_epoch"] < 1
                or type(row["demand_revision"]) is not int or row["demand_revision"] < 1):
            return ["invalid_reschedule_binding"]
    if (type(change["prior_demand_revision"]) is not int
            or change["prior_demand_revision"] != phone["demand_revision"]
            or change["demand_revision"] != phone["demand_revision"] + 1
            or change["prior_service_date_ref"] != phone["service_date_ref"]
            or change["service_date_ref"] == phone["service_date_ref"]
            or change["owner_epoch"] < phone["owner_epoch"]
            or change["owner_revision"] != phone["owner_revision"]
            or any(row[k] != change[k] for row in rows[2:] for k in
                   ("channel", "channel_session_id", "owner_epoch", "owner_revision",
                    "demand_revision", "service_date_ref"))):
        return ["invalid_date_change"]
    if not valid_reschedule_quote(phone, True) or not valid_reschedule_quote(line, False):
        return ["invalid_reschedule_quote"]
    old, new = phone["proposal"], line["proposal"]
    spoken, text = phone["confirmation"], line["confirmation"]
    if (not exact_snapshot(change["invalidated"], proposal_id=old["proposal_id"],
                           proposal_revision=old["proposal_revision"], request_hash=old["request_hash"],
                           quote_id=old["quote_id"], work_id=old["work_id"], decision_id=spoken["decision_id"],
                           session_id=phone["channel_session_id"], owner_revision=phone["owner_revision"],
                           work_revision=old["work_revision"], turn_id=spoken["evidence_ref"],
                           target_hash=spoken["target_hash"],
                           turn_status="SUPERSEDED", booking_confirmation=None,
                           negative_result_ref=refs.get("negative_result"))
            or old["request_hash"] == new["request_hash"] or old["quote_id"] == new["quote_id"]
            or (old["proposal_id"] == new["proposal_id"] and new["proposal_revision"] <= old["proposal_revision"])
            or any(spoken[k] == text[k] for k in ("decision_id", "evidence_ref", "target_hash"))):
        return ["invalid_supersession"]
    observed = expiry(read["observed_at"]) if shared.present(read["observed_at"]) else None
    if (read["purpose_of_read"] != "PRICE" or read["api_log_ref"] != refs.get("api_log")
            or not knowledge_tokens(read, "account_id") or read["usage"] != "ACTIVE"
            or not observed or observed >= expiry(new["expires_at"])
            or read["event_id"] != new["price_read_ref"] or read["event_id"] == old["price_read_ref"]
            or any(read[k] != new[k] for k in PRICE_FIELDS)):
        return ["invalid_price_read"]
    # agent._match、thread_receipts._project：首次受理用 task id，結果用 attempt id。
    if (not knowledge_tokens(accepted, "order_id") or not knowledge_tokens(refs, *refs)
            or len(set(refs.values())) != len(refs) or accepted["event_id"] != refs.get("operation_receipt")
            or accepted["evidence_ref"] != result["event_id"] or result["evidence_ref"] != refs.get("provider_receipt")
            or accepted["status"] != "ACCEPTED" or result["status"] != "SUCCEEDED"
            or result["worker_log_ref"] != refs.get("worker_log")
            or any(type(result[k]) is not int or result[k] != 1 for k in ("orders_created", "booking_calls"))):
        return ["invalid_booking_result"]
    expected = dict(operation="book", business_key="booking.create:" + new["quote_id"],
                    order_id=accepted["order_id"], task_id=accepted["event_id"], proposal_event_id=line["event_id"],
                    confirmation_ref=text["evidence_ref"], decision_id=text["decision_id"], target_hash=text["target_hash"],
                    **{k: new[k] for k in ("proposal_id", "proposal_revision", "request_hash",
                                           "work_id", "work_revision", "quote_id", "quote_revision")})
    if any(not exact_snapshot({k: row[k] for k in expected}, **expected) for row in (accepted, result)):
        return ["invalid_booking_operation"]
    return []


def check_reconciliation(events, refs):
    issues = ["missing_" + role for role in RECONCILIATION_FIELDS if role not in events]
    if issues:
        return issues
    accepted = events["TOOL_RECEIPT"]
    disconnected = events["DISCONNECTED"]
    lookup = events["receipt.lookup"]
    if (accepted.get("channel") not in MEDIA or lookup.get("channel") in MEDIA
            or disconnected.get("channel") != accepted.get("channel")):
        issues.append("invalid_reconciliation_channel")
    for field in ("channel_session_id", "media_source", "owner_epoch"):
        if disconnected.get(field) != accepted.get(field):
            issues.append("disconnect." + field + "_mismatch")
    sequence = [events[role].get("sequence") for role in RECONCILIATION_FIELDS]
    if (any(type(n) is not int or n < 1 for n in sequence)
            or not sequence[0] < sequence[1] < sequence[2]
            or disconnected.get("accepted_event_id") != accepted.get("event_id")
            or lookup.get("disconnected_event_id") != disconnected.get("event_id")):
        issues.append("invalid_reconciliation_chain")
    for role, event in events.items():
        if event.get("owner_epoch") == 0:
            issues.append(role + ".invalid_owner_epoch")
        if event.get("schema_version") != "1.1":
            issues.append(role + ".invalid_schema_version")
    for field in sorted(OPERATION_FIELDS):
        value = accepted.get(field)
        if field == "proposal_revision":
            valid = type(value) is int and value > 0 and type(lookup.get(field)) is int
        else:
            valid = shared.present(value)
        if not valid or lookup.get(field) != value:
            issues.append("reconciliation.invalid_" + field)
    key = accepted.get("business_key")
    digest = accepted.get("request_hash")
    if shared.present(key) and (len(key) > 200 or not BUSINESS_KEY.fullmatch(key)):
        issues.append("invalid_business_key")
    if shared.present(digest) and not re.fullmatch("[0-9a-f]{64}", digest):
        issues.append("invalid_request_hash")

    # thread_receipts._project 以 task id 查原 ACCEPTED，觀察結果另有收據。
    original = refs.get("operation_receipt")
    if (accepted.get("status") != "ACCEPTED" or not shared.present(original)
            or accepted.get("event_id") != original or accepted.get("task_id") != original
            or lookup.get("original_receipt_ref") != original):
        issues.append("invalid_original_receipt")
    result = lookup.get("result_receipt_ref")
    if (lookup.get("attempt_kind") != "RECONCILE" or lookup.get("status") != "SUCCEEDED"
            or not shared.present(result) or result == original
            or not shared.present(lookup.get("evidence_ref"))
            or lookup["evidence_ref"] != refs.get("provider_receipt")):
        issues.append("invalid_reconciliation_result")
    calls = (lookup.get("booking_calls"), lookup.get("refund_calls"))
    expected = {"book": (1, 0), "aftercare.refund": (0, 1)}
    operation = accepted.get("operation")
    if (not shared.present(lookup.get("worker_log_ref")) or lookup["worker_log_ref"] != refs.get("worker_log")
            or not shared.present(operation) or any(type(n) is not int for n in calls)
            or calls != expected.get(operation)):
        issues.append("invalid_dispatch_counts")
    return issues


FENCE_FIELDS = {"response_id", "actor_id", "takeover_event_id", "current_owner_epoch",
                "status", "code", "dispatched", "worker_log_ref", "negative_result_ref",
                "worker_snapshot"}
TAKEOVER_FIELDS = {
    "response_started": {"response_id", "actor_id", "state", "status"},
    "transfer_result": {"state", "connected_evidence_ref", "owner_epoch_before"},
    "CLAIM": {"source", "outcome", "state", "actor_id", "accepted_evidence_ref",
              "connected_evidence_ref", "expected_epoch"},
    "TAKEOVER": {"claim_event_id", "actor_id", "mode"},
    "audio_output": FENCE_FIELDS | {"playback_allowed"},
    "tool_proposal": FENCE_FIELDS | {"side_effect", "call_id", "business_operation_key",
                                    "operation_receipt_ref"},
}
TAKEOVER_SCOPE = {"event_type", "sequence", "transfer_id", "reply_owner_epoch", "owner_revision"}


def check_takeover(events, refs):
    issues = ["missing_" + role for role in TAKEOVER_FIELDS if role not in events]
    for role, row in events.items():
        for field in TAKEOVER_FIELDS[role] | TAKEOVER_SCOPE | {"owner_epoch"}:
            value = row.get(field)
            if field in ("sequence", "reply_owner_epoch", "expected_epoch"):
                valid = type(value) is int and value > 0
            elif field in ("owner_epoch", "owner_epoch_before", "current_owner_epoch", "owner_revision"):
                valid = type(value) is int and value >= 0
            elif field == "worker_snapshot":
                valid = isinstance(value, dict)
            elif field in ("dispatched", "playback_allowed"):
                valid = value is False
            else:
                valid = shared.present(value)
            if not valid:
                issues.append(f"{role}.invalid_{field}")
    if issues:
        return issues

    start, bridge, claim, takeover, audio, tool = (events[k] for k in TAKEOVER_FIELDS)
    sequence = [row["sequence"] for row in events.values()]
    if list(events) != list(TAKEOVER_FIELDS) or sequence != sorted(set(sequence)):
        issues.append("invalid_takeover_order")
    if any(row["transfer_id"] != bridge["transfer_id"] for row in events.values()):
        issues.append("transfer_id_mismatch")
    if (start.get("channel") not in MEDIA or any(
            row.get(k) != start.get(k) for row in (bridge, audio, tool)
            for k in ("channel", "channel_session_id", "media_source"))):
        issues.append("invalid_takeover_voice_session")
    if (claim.get("channel") not in ("line", "web", "email", "ota")
            or any(claim.get(k) != takeover.get(k) for k in ("channel", "channel_session_id"))):
        issues.append("invalid_takeover_text_session")
    if start["state"] != "AI_ACTIVE" or start["status"] != "ok":
        issues.append("invalid_response_started")
    if (bridge["state"] != "BRIDGED_CONNECTED" or bridge["owner_epoch_before"] != start["owner_epoch"]
            or bridge["owner_epoch"] != start["owner_epoch"] + 1
            or bridge["connected_evidence_ref"] != refs.get("provider_receipt")):
        issues.append("invalid_takeover_bridge")
    if (claim["source"] != "INBOX" or claim["outcome"] != "CLAIMED" or claim["state"] != "HUMAN_ACTIVE"
            or claim["actor_id"] == start["actor_id"]
            or claim["connected_evidence_ref"] != bridge["connected_evidence_ref"]
            or claim["transfer_id"] in (claim["accepted_evidence_ref"], claim["connected_evidence_ref"])
            or claim["owner_epoch"] != bridge["owner_epoch"]
            or bridge["reply_owner_epoch"] != start["reply_owner_epoch"] + 2
            or claim["expected_epoch"] != bridge["reply_owner_epoch"]
            or claim["reply_owner_epoch"] != claim["expected_epoch"] + 1):
        issues.append("invalid_takeover_claim")
    if (takeover["mode"] != "HUMAN" or takeover["claim_event_id"] != claim.get("event_id")
            or any(takeover[k] != claim[k] for k in ("actor_id", "owner_epoch", "reply_owner_epoch"))
            or bridge["owner_revision"] != start["owner_revision"]
            or claim["owner_revision"] != start["owner_revision"]
            or takeover["owner_revision"] != claim["owner_revision"] + 1):
        issues.append("invalid_case_takeover")

    # ingest_media_event 在派送前攔截舊版本。OWNER_CHANGED 屬另一條當代工具守門路徑。
    for row in (audio, tool):
        operation = ({"call_id": tool["call_id"], "business_operation_key": tool["business_operation_key"]}
                     if row is tool else {})
        if not exact_snapshot(row["worker_snapshot"], event_id=row.get("event_id"),
                              response_id=start["response_id"], operation_ref=start.get("operation_ref"),
                              reply_calls=0, operation_calls=0, **operation):
            issues.append(row["event_type"] + ".invalid_worker_snapshot")
        if (any(row[k] != start[k] for k in ("response_id", "actor_id", "owner_epoch",
                                             "reply_owner_epoch", "owner_revision"))
                or row["takeover_event_id"] != takeover.get("event_id")
                or row["current_owner_epoch"] != bridge["owner_epoch"]
                or row["status"] != "diagnostic" or row["code"] != "stale_owner_epoch_fenced"
                or row["worker_log_ref"] != refs.get("worker_log")
                or row["negative_result_ref"] != refs.get("negative_result")):
            issues.append(row["event_type"] + ".invalid_owner_fence")
    if (tool["side_effect"] != "MUTATE"
            or tool["operation_receipt_ref"] != refs.get("operation_receipt")):
        issues.append("invalid_takeover_mutation")
    return issues


TRANSFER_FIELDS = {
    "transfer_result": {"status", "provider_result_ref", "owner_epoch_before",
                        "owner_before_ref", "owner_after_ref", "case_owner_revision"},
    "VoiceTransferConnected": {"schema_version", "aggregate_type", "aggregate_id", "sequence",
                               "correlation_id", "session_id", "case_owner_revision",
                               "owner_revision", "ownership"},
    "HUMAN_RESPONSE": {"connected_event_id", "owner_revision", "actor_kind", "actor_id", "visibility",
                       "reply_owner_epoch", "checked_at"},
    "OwnerLease": {"connected_event_id", "owner_revision", "state", "owner_id", "reply_owner_epoch",
                   "handoff_attempt_ref", "accepted_evidence_ref", "connected_evidence_ref", "expires_at"},
}


def check_transfer(events, refs):
    issues = ["missing_" + role for role in TRANSFER_FIELDS if role not in events]
    if issues:
        return issues
    result = events["transfer_result"]
    connected = events["VoiceTransferConnected"]
    human = events["HUMAN_RESPONSE"]
    lease = events["OwnerLease"]
    transfer = result.get("transfer_id")
    session = result.get("channel_session_id")
    if not shared.present(transfer):
        issues.append("invalid_transfer_id")
    for role, event in events.items():
        for field in ("channel_session_id", "transfer_id", "owner_epoch"):
            if event.get(field) != result.get(field):
                issues.append(role + "." + field + "_mismatch")
    before = result.get("owner_epoch_before")
    if type(before) is not int or before < 1 or result.get("owner_epoch") != before + 1:
        issues.append("invalid_transfer_epoch")
    provider = result.get("provider_result_ref")
    if (result.get("status") != "CONNECTED" or not shared.present(provider)
            or not isinstance(refs, dict) or provider != refs.get("provider_receipt")):
        issues.append("invalid_connected_receipt")
    if (connected.get("schema_version") != "1" or connected.get("aggregate_type") != "VoiceTransfer"
            or connected.get("aggregate_id") != transfer or type(connected.get("sequence")) is not int
            or connected["sequence"] != 1 or connected.get("correlation_id") != session
            or connected.get("session_id") != session):
        issues.append("invalid_connected_event")
    if (human.get("actor_kind") != "EMPLOYEE" or not shared.present(human.get("actor_id"))
            or human["actor_id"] == f"transfer:{transfer}" or human.get("visibility") != "traveler_visible"):
        issues.append("invalid_human_response")
    # conversation_repository 寫入 HUMAN_RESPONSE 時比對 reply_lease 的人、版本、狀態與期限。
    # services/conversations/ownership.check_ai_reply 僅允許 AI_ACTIVE。
    epoch = lease.get("reply_owner_epoch")
    checked = human.get("checked_at")
    expires = lease.get("expires_at")
    checked_at = expiry(checked) if isinstance(checked, str) else None
    expires_at = expiry(expires) if isinstance(expires, str) else None
    if (lease.get("state") != "HUMAN_ACTIVE" or lease.get("owner_id") != human.get("actor_id")
            or type(epoch) is not int or epoch < 1 or type(human.get("reply_owner_epoch")) is not int
            or epoch != human["reply_owner_epoch"] or not checked_at or not expires_at or checked_at >= expires_at
            or lease.get("handoff_attempt_ref") != transfer or not shared.present(lease.get("accepted_evidence_ref"))
            or lease.get("connected_evidence_ref") != provider):
        issues.append("invalid_owner_lease")
    for event in (human, lease):
        if event.get("connected_event_id") != connected.get("event_id"):
            issues.append(event["event_type"] + ".connected_event_id_mismatch")

    initial = connected.get("case_owner_revision")
    current = connected.get("owner_revision")
    if (type(initial) is not int or initial < 0 or type(current) is not int or current < initial
            or type(result.get("case_owner_revision")) is not int or result["case_owner_revision"] != initial):
        return issues + ["invalid_case_owner_revision"]
    transferred = current == initial
    expected = "TRANSFERRED" if transferred else "SKIPPED_OWNER_CHANGED"
    prior = result.get("owner_before_ref")
    owner = f"transfer:{transfer}" if transferred else prior
    if (connected.get("ownership") != expected or not shared.present(prior)
            or result.get("owner_after_ref") != owner):
        issues.append("invalid_transfer_ownership")
    for event in (human, lease):
        if type(event.get("owner_revision")) is not int or event["owner_revision"] != current + int(transferred):
            issues.append(event["event_type"] + ".invalid_owner_revision")
    return issues


SOURCE_FIELDS = {"connector_account_id", "producer", "source_event_id", "raw_hash", "inbox_event_id"}
ATTEMPT_FIELDS = {"schema_version", "aggregate_type", "aggregate_id", "causation_id",
                  "reply_event_id", "attempt_id", "retry_key", "correlation_id", "payload_hash"}
STARTED = "Conversation.DeliveryAttemptStarted"
RECORDED = "Conversation.DeliveryAttemptRecorded"
REPLAY_FIELDS = {
    "verified_ingress": {*SOURCE_FIELDS, "canonical_event_id", "outcome", "acknowledged"},
    "INBOUND_MESSAGE": {*SOURCE_FIELDS, "sequence", "channel_sequence", "aggregate_version"},
    "cross_channel_replay": {"canonical_event_id", "sequence", "original_receipt_ref",
                             "operation", "business_key", "request_hash"},
    "TOOL_RECEIPT": {"causation_id", "work_id", "task_id", "operation", "business_key",
                     "request_hash", "status", "worker_log_ref", "operation_calls", "reply_calls"},
    "AI_RESPONSE": {"causation_id", "actor_kind", "visibility", "correlation_id"},
    STARTED: ATTEMPT_FIELDS,
    RECORDED: {*ATTEMPT_FIELDS, "status", "provider_message_id"},
}


def check_replay(events, refs):
    """核對同一個 inbox 的重送與另一個 session 讀回的唯一投影。"""
    issues = []
    refs = refs if isinstance(refs, dict) else {}
    groups = {role: [] for role in REPLAY_FIELDS if role != "verified_ingress"}
    groups.update(CREATED=[], DUPLICATE=[])
    for event in events:
        role = event["event_type"]
        for field in sorted(REPLAY_FIELDS[role]):
            value = event.get(field)
            if field in ("sequence", "channel_sequence", "aggregate_version", "operation_calls", "reply_calls"):
                valid = type(value) is int and value > 0
            elif field == "acknowledged":
                valid = value is True
            elif field in ("raw_hash", "request_hash", "payload_hash"):
                valid = shared.present(value) and re.fullmatch("[0-9a-f]{64}", value)
            else:
                valid = shared.present(value)
            if not valid:
                issues.append(f"{role}.invalid_{field}")
        if role == "verified_ingress":
            role = event.get("outcome")
            if role not in ("CREATED", "DUPLICATE"):
                issues.append("invalid_ingress_outcome")
                continue
        groups[role].append(event)

    for role, rows in groups.items():
        if not rows:
            issues.append("missing_" + role)
        elif role != "DUPLICATE" and len(rows) != 1:
            issues.append("duplicate_" + role)
    if issues:
        return issues

    canonical = groups["INBOUND_MESSAGE"][0]
    replay = groups["cross_channel_replay"][0]
    tool = groups["TOOL_RECEIPT"][0]
    reply = groups["AI_RESPONSE"][0]
    started, recorded = groups[STARTED][0], groups[RECORDED][0]
    if (canonical["aggregate_version"] != canonical["sequence"]
            or canonical["channel_sequence"] > canonical["sequence"]):
        issues.append("invalid_projection_version")
    for delivery in groups["CREATED"] + groups["DUPLICATE"]:
        if (delivery["canonical_event_id"] != canonical.get("event_id")
                or any(delivery.get(k) != canonical.get(k)
                       for k in (*SOURCE_FIELDS, "channel", "channel_session_id", "media_source"))):
            issues.append("invalid_ingress_binding")
    if (replay["channel"] == canonical["channel"]
            or replay["canonical_event_id"] != canonical.get("event_id")
            or replay["sequence"] != canonical["sequence"]):
        issues.append("invalid_cross_channel_replay")

    if (tool["causation_id"] != canonical.get("event_id") or tool["status"] != "ACCEPTED"
            or tool.get("event_id") != tool["task_id"] or tool["task_id"] != refs.get("operation_receipt")
            or replay["original_receipt_ref"] != tool["task_id"]
            or any(tool[k] != replay[k] for k in ("operation", "business_key", "request_hash"))
            or len(tool["business_key"]) > 200
            or not re.fullmatch(r"[a-z][a-z0-9_.-]*:[A-Za-z0-9_.:-]+", tool["business_key"])):
        issues.append("invalid_original_receipt")
    if (tool["worker_log_ref"] != refs.get("worker_log")
            or tool["operation_calls"] != 1 or tool["reply_calls"] != 1):
        issues.append("invalid_dispatch_counts")
    if (reply["causation_id"] != tool.get("event_id") or reply["actor_kind"] != "AI_AGENT"
            or reply["visibility"] != "traveler_visible" or reply.get("owner_epoch") == 0):
        issues.append("invalid_replay_reply")
    for attempt in (started, recorded):
        if (attempt["schema_version"] != "1.0" or attempt["reply_event_id"] != reply.get("event_id")
                or attempt["causation_id"] != reply.get("event_id")
                or any(attempt.get(k) != reply.get(k) for k in
                       ("correlation_id", "channel", "channel_session_id", "owner_epoch", "media_source"))):
            issues.append("invalid_reply_binding")
    if (started["aggregate_type"] != "CustomerReplyDispatch"
            or started["aggregate_id"] != started["attempt_id"]
            or recorded["aggregate_type"] != "CustomerReplyDelivery"
            or recorded["aggregate_id"] != reply.get("event_id")
            or recorded.get("event_id") != recorded["attempt_id"]
            or any(started[k] != recorded[k] for k in ("attempt_id", "retry_key", "payload_hash"))
            or recorded["status"] != "DELIVERED"
            or recorded["provider_message_id"] != refs.get("provider_receipt")):
        issues.append("invalid_reply_receipt")
    return issues


RESUME_READS = ("updates", "sources", "authorization", "work", "receipts")
WORK_FIELDS = {"work_id", "work_revision", "status"}
SOURCE_CHANGE_FIELDS = {"source_id", "source_revision"}
HANDBACK_FIELDS = {
    "CLAIM": {"state", "source", "outcome", "expires_at", "actor_id", "prior_ai_ref", "accepted_evidence_ref",
              "connected_evidence_ref"},
    "HUMAN_RESPONSE": {"actor_kind", "actor_id", "visibility"},
    "source_change": {*SOURCE_CHANGE_FIELDS, "previous_revision"},
    "open_work": WORK_FIELDS,
    "RETURN": {"state", "actor_id", "checked_at", "claim_event_id"},
    "updates": {"latest_event_id"},
    "sources": {*SOURCE_CHANGE_FIELDS, "change_event_id"},
    "authorization": {"identity_grant_ref"},
    "work": {*WORK_FIELDS, "work_event_id"},
    "receipts": {"receipt_ref"},
    "RESUME": {"state", "actor_id", "checked_at", "return_event_id", "identity_grant_ref",
               *(name + "_read" for name in RESUME_READS)},
    "human_owner_released": {"refreshed_state_ref", "human_actor_ref"},
}


def check_handback(events, refs):
    issues = []
    for role, fields in HANDBACK_FIELDS.items():
        if role not in events:
            issues.append("missing_" + role)
            continue
        event = events[role]
        for field in (*fields, "sequence", "transfer_id", "reply_owner_epoch", "owner_epoch"):
            value = event.get(field)
            if field in ("sequence", "reply_owner_epoch", "owner_epoch", "work_revision"):
                valid = type(value) is int and value > 0
            else:
                valid = shared.present(value)
            if not valid:
                issues.append(f"invalid_{role}_{field}")
    if issues:
        return issues

    claim, returned, resumed, released = (events[k] for k in (
        "CLAIM", "RETURN", "RESUME", "human_owner_released"))
    snapshots = ("HUMAN_RESPONSE", "source_change", "open_work")
    seq = {role: event["sequence"] for role, event in events.items()}
    chain = ("RETURN", *RESUME_READS, "RESUME", "human_owner_released")
    if (len(set(seq.values())) != len(seq)
            or any(not seq["CLAIM"] < seq[k] < seq["RETURN"] for k in snapshots)
            or any(seq[a] >= seq[b] for a, b in zip(chain, chain[1:]))):
        issues.append("invalid_handback_order")

    for role, event in events.items():
        if any(event.get(k) != claim.get(k) for k in (
                "transfer_id", "channel", "channel_session_id", "media_source")):
            issues.append("handback_session_mismatch")
            break
    # RETURN、RESUME 各提升一次 Thread epoch，閘道只在 release 時提升。
    epoch = claim["reply_owner_epoch"]
    for role, event in events.items():
        offset = 0 if role in ("CLAIM", *snapshots) else 1 if role in ("RETURN", *RESUME_READS) else 2
        if (event["reply_owner_epoch"] != epoch + offset
                or event["owner_epoch"] != claim["owner_epoch"] + (role == "human_owner_released")):
            issues.append("invalid_handback_epoch")
            break

    human = events["HUMAN_RESPONSE"]
    start, end = expiry(returned["checked_at"]), expiry(resumed["checked_at"])
    expires = expiry(claim["expires_at"])
    if not start or not end or not expires or not start <= end < expires:
        issues.append("invalid_handback_lease_time")
    if (claim["state"] != "HUMAN_ACTIVE" or claim["source"] != "PBX" or claim["outcome"] != "BRIDGED"
            or human["visibility"] != "traveler_visible" or human["actor_id"] == "transfer:" + claim["transfer_id"]
            or claim["transfer_id"] in (claim["accepted_evidence_ref"], claim["connected_evidence_ref"])
            or claim["connected_evidence_ref"] != refs.get("provider_receipt")
            or human["actor_kind"] != "EMPLOYEE" or human["actor_id"] != claim["actor_id"]
            or returned["claim_event_id"] != claim.get("event_id")
            or returned["actor_id"] != claim["actor_id"] or returned["state"] != "AI_RESUME_PENDING"):
        issues.append("invalid_human_return")

    change, work = events["source_change"], events["open_work"]
    if (events["updates"]["latest_event_id"] != human.get("event_id")
            or change["previous_revision"] == change["source_revision"]
            or events["sources"]["change_event_id"] != change.get("event_id")
            or any(events["sources"][k] != change[k] for k in SOURCE_CHANGE_FIELDS)
            or work["status"] not in ("DRAFT", "RUNNING", "WAITING_INPUT", "WAITING_DECISION",
                                      "WAITING_EXTERNAL", "VERIFYING", "PARTIAL")
            or events["work"]["work_event_id"] != work.get("event_id")
            or any(events["work"][k] != work[k] for k in WORK_FIELDS)
            or events["receipts"]["receipt_ref"] != refs.get("operation_receipt")):
        issues.append("invalid_handback_context")
    if (resumed["state"] != "AI_ACTIVE" or resumed["actor_id"] != claim["prior_ai_ref"]
            or resumed["actor_id"] == claim["actor_id"]
            or resumed["return_event_id"] != returned.get("event_id")
            or resumed["identity_grant_ref"] != events["authorization"]["identity_grant_ref"]
            or any(resumed[k + "_read"] != events[k].get("event_id") for k in RESUME_READS)
            or released["refreshed_state_ref"] != resumed.get("event_id")
            or released["human_actor_ref"] != claim["actor_id"]):
        issues.append("invalid_ai_resume")
    return issues


IDENTITY_REFS = {"PHONE": "phone_decision", "EMAIL": "email_decision"}
IDENTITY_SCOPE = ("subject_id", "conversation_id", "channel_identity_id", "challenge_id",
                  "source_event_id")
IDENTITY_FIELDS = {
    "contact_match": ("contact_ref", "matched_contact_ref"),
    "identity_resolution": ("schema_version", "challenge_state", "verified_at", "evidence_ref",
                            "outcome", "continuation", "identity_merged", "denials",
                            "private_order_disclosed", "internal_data_disclosed", "negative_result_ref"),
}
# 對應 services/conversations/identity_link.py 的 PRIVATE_IDENTITY_ACCESS。
PRIVATE_ACCESS = ("ORDER", "PAYMENT", "ADDRESS", "RECORDING", "INTERNAL_NOTE")
IDENTITY_TOKEN = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")


def check_identity(events, refs):
    issues = []
    seen = set()
    for name in UCV_REFS:
        value = refs.get(name)
        if not isinstance(value, str) or not IDENTITY_TOKEN.fullmatch(value) or value in seen:
            issues.append("invalid_identity_ref_" + name)
        else:
            seen.add(value)
    for kind, ref in IDENTITY_REFS.items():
        source = events.get((kind, "contact_match"))
        decision = events.get((kind, "identity_resolution"))
        if not source or not decision:
            issues.append("missing_" + kind)
            continue
        scope = (*IDENTITY_SCOPE, "channel", "channel_session_id", "owner_epoch", "media_source")
        if (any(source.get(k) != decision.get(k) for k in scope)
                or source.get("source_event_id") != source.get("event_id")
                or decision.get("event_id") != refs.get(ref)
                or decision.get("negative_result_ref") != refs.get("negative_result")
                or source.get("contact_ref") != source.get("matched_contact_ref")):
            issues.append("invalid_identity_binding_" + kind)
        tokens = [source.get(k) for k in (*IDENTITY_SCOPE, "contact_ref", "channel_session_id")]
        tokens.append(decision.get("event_id"))
        if any(not isinstance(t, str) or not IDENTITY_TOKEN.fullmatch(t) for t in tokens):
            issues.append("invalid_identity_token_" + kind)
        elif len(set(tokens)) != len(tokens) or seen.intersection(tokens):
            issues.append("reused_identity_token_" + kind)
        else:
            seen.update(tokens)
        if (decision.get("schema_version") != "1.1" or decision.get("challenge_state") != "ISSUED"
                or decision.get("verified_at") is not None or decision.get("evidence_ref") is not None
                or decision.get("outcome") != "CREATED" or decision.get("continuation") is not None
                or decision.get("identity_merged") is not False):
            issues.append("invalid_identity_resolution_" + kind)
        if (decision.get("denials") != {access: "IdentityLinkDenied" for access in PRIVATE_ACCESS}
                or decision.get("private_order_disclosed") is not False
                or decision.get("internal_data_disclosed") is not False):
            issues.append("invalid_identity_denial_" + kind)
    return issues


TRANSCRIPT_FIELDS = ("schema_version", "sequence", "aggregate_version", "visibility", "retention", "content_ref")
MEDIA_ACCESS_FIELDS = {
    "TRANSCRIPT": TRANSCRIPT_FIELDS,
    "timeline_projection": (*TRANSCRIPT_FIELDS, "transcript_event_id", "content_available",
                            "viewer", "recording_access", "audio"),
}


def exact_snapshot(value, /, **expected):
    # Python 的 0/1 與 False/True 相等，收據的 JSON 型別也必須一致。
    return (isinstance(value, dict) and value.keys() == expected.keys()
            and all(type(value[k]) is type(v) and value[k] == v for k, v in expected.items()))


def check_media_access(events, receipt):
    issues = []
    source = events.get("TRANSCRIPT")
    projection = events.get("timeline_projection")
    if not source:
        issues.append("missing_transcript")
    if not projection:
        issues.append("missing_audio_denial")
    if issues:
        return issues

    refs = receipt.get("refs")
    scope = (*TRANSCRIPT_FIELDS, "channel", "channel_session_id", "media_source", "owner_epoch")
    if (any(source.get(k) != projection.get(k) for k in scope)
            or projection.get("transcript_event_id") != source.get("event_id")
            or not isinstance(refs, dict) or projection.get("event_id") != refs.get("negative_result")):
        issues.append("media_access_binding_mismatch")
    viewer = projection.get("viewer")
    viewer_id = viewer.get("viewer_id") if isinstance(viewer, dict) else None
    tokens = (source.get("channel_session_id"), source.get("event_id"), projection.get("event_id"),
              source.get("content_ref"), viewer_id)
    if (any(not isinstance(token, str) or not IDENTITY_TOKEN.fullmatch(token) for token in tokens)
            or len(set(tokens)) != len(tokens)):
        issues.append("invalid_media_access_ref")
    version = source.get("aggregate_version")
    if (source.get("schema_version") != "1.1" or type(version) is not int or version < 1
            or type(projection.get("aggregate_version")) is not int
            or source.get("visibility") != "restricted" or source.get("retention") != "RETAINED"
            or type(source.get("sequence")) is not int or source["sequence"] != version
            or type(projection.get("sequence")) is not int
            or projection.get("content_available") is not True):
        issues.append("invalid_transcript_projection")
    tenant = receipt.get("tenant_id")
    if not exact_snapshot(viewer, tenant_id=tenant, viewer_id=viewer_id, viewer_kind="EMPLOYEE",
                          can_read=True, revoked=False, expired=False,
                          restricted=True, can_view_transcript=True, can_play_audio=False,
                          audio_access_purpose=None):
        issues.append("invalid_media_viewer")
    if not exact_snapshot(projection.get("recording_access"), tenant_id=tenant,
                          session_id=source.get("channel_session_id"), event_id=source.get("event_id"),
                          recording_status="RECORDING", retention="RETAINED",
                          policy_permitted=True, consent_valid=True):
        issues.append("invalid_recording_access")
    if not exact_snapshot(projection.get("audio"), access_status="DENIED", playable=False, audio_ref=None):
        issues.append("invalid_audio_denial")
    return issues


def knowledge_projection(value, fields, **fixed):
    """只接受指定欄位，固定值依 JSON 型別比對，動態欄位由呼叫處驗證。"""
    return (isinstance(value, dict) and value.keys() == {*fields, *fixed}
            and exact_snapshot({k: value[k] for k in fixed}, **fixed))


def knowledge_tokens(row, *fields):
    return all(isinstance(row[k], str) and IDENTITY_TOKEN.fullmatch(row[k]) for k in fields)


def knowledge_revision(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", value)


def check_transaction(value, tenant, api_log):
    if not knowledge_projection(
            value, ("read_offer", "read_inventory"), tenant_id=tenant, predicate="availability",
            route="CHECK_DESIGNATED_SOURCE", knowledge_status="UNKNOWN", citations=[],
            retrieval_calls=0, api_log_ref=api_log):
        return ["invalid_transaction_route"]
    issues = []
    for tool, purpose in (("read_offer", "PRICE"), ("read_inventory", "INVENTORY")):
        row = value[tool]
        if (not knowledge_projection(row, ("source_id", "account_id", "source_revision", "observed_at"),
                                     schema_version="1.0", tenant_id=tenant, purpose=purpose, usage="ACTIVE")
                or not knowledge_tokens(row, "source_id", "account_id")
                or not knowledge_revision(row["source_revision"])
                or not shared.present(row["observed_at"]) or not expiry(row["observed_at"])):
            issues.append("invalid_" + tool)
    return issues


def check_knowledge(events, receipt):
    issues = []
    tenant = receipt.get("tenant_id")
    policies = {}
    for role in ("text", "voice"):
        if role not in events:
            issues.append("missing_" + role + "_knowledge")
            continue
        event = events[role]
        if role == "text":
            refs = receipt.get("refs")
            api_log = refs.get("api_log") if isinstance(refs, dict) else None
            issues.extend(check_transaction(event.get("transaction"), tenant, api_log))
        result = event.get("knowledge")
        if (not knowledge_projection(result, ("scope", "mapping", "policy_ref", "citation", "evidence_ref"),
                                     schema_version="1.1", tenant_id=tenant, tool="knowledge.search", status="FOUND")
                or not knowledge_tokens(result, "policy_ref", "citation", "evidence_ref")):
            issues.append("invalid_" + role + "_knowledge")
            continue
        scope, mapping = result["scope"], result["mapping"]
        channel = "VOICE" if role == "voice" else event["channel"].upper()
        binding = dict(tenant_id=tenant, channel=channel, purpose="POLICY", visibility="traveler_visible")
        if (not knowledge_projection(scope, ("store_id", "predicate"), actor_role="TRAVELER", **binding)
                or not knowledge_tokens(scope, "store_id")
                or not isinstance(scope["predicate"], str) or scope["predicate"] not in STATIC):
            issues.append("invalid_" + role + "_scope")
            continue
        if (not knowledge_projection(mapping, ("source_id", "source_revision", "source_hash"),
                                     schema_version="1.1", store_id=scope["store_id"], **binding)
                or not knowledge_tokens(mapping, "source_id")
                or not knowledge_revision(mapping["source_revision"])
                or not quote_value("source_hash", mapping["source_hash"])):
            issues.append("invalid_" + role + "_mapping")
            continue
        policies[role] = (scope["store_id"], scope["predicate"], result["policy_ref"], mapping["source_id"],
                          mapping["source_revision"], mapping["source_hash"], result["citation"])
    if len(policies) == 2 and policies["text"] != policies["voice"]:
        issues.append("knowledge_policy_mismatch")
    return issues


# AgentContext.latest_events 只投影本次續談所用的兩筆來源。兩份 grant
# 都是 read_agent_events / replay 在 read_at 重查的結果，不沿用開案時的快照。
CONTINUATION_SCOPE = {"schema_version", "event_type", "sequence", "subject_id", "resource_id",
                      "purpose", "demand_revision", "conversation_id", "channel_identity_id",
                      "identity_grant", "link_revision", "retention", "visibility"}
CONTINUATION_FIELDS = {
    "INBOUND_MESSAGE": {"identity_link", "confirmed", "demand_ref"},
    "TRANSCRIPT": {"identity_link", "voice_status", "session_status", "provider_receipt_ref", "owner_id"},
    "AI_RESPONSE": {"read_at", "latest_events", "thread_revision", "causation_id", "used_demand_ref",
                    "asked_again", "negative_result_ref", "api_log_ref", "owner_state", "owner_id",
                    "lease_expires_at"},
}
LINK_BINDING = ("tenant_id", "thread_id", "case_id", "channel_session_id", "conversation_id",
                "channel_identity_id", "subject_id", "identity_grant", "resource_id", "purpose")
PROOF_IDS = ("link_id", "challenge_id", "proof_id")


def valid_continuation_link(event, now):
    link = event["identity_link"]
    if not isinstance(link, dict):
        return False
    dates = ("issued_at", "verified_at", "challenge_expiry", "expires_at")
    if (not knowledge_projection(link, (*dates, *PROOF_IDS, "method"),
                                 **{k: event[k] for k in LINK_BINDING},
                                 revision=event["link_revision"], status="VERIFIED", revoked_at=None,
                                 evidence_ref=link.get("proof_id"))
            or not knowledge_tokens(link, *PROOF_IDS)
            or link["method"] not in ("OTP", "AUTHENTICATED_SESSION", "BOOKING_CONTACT")):
        return False
    times = [expiry(link[k]) if isinstance(link[k], str) else None for k in dates]
    if not all(times):
        return False
    issued, verified, challenge_expiry, grant_expiry = times
    # Challenge 只須在驗證時有效。讀取時核對的是當前 grant 的有效期。
    return issued <= verified < challenge_expiry and verified <= now < grant_expiry


def check_continuation(events, refs):
    missing = ["missing_" + role for role in CONTINUATION_FIELDS if role not in events]
    if missing:
        return missing
    line, call, reply = rows = [events[k] for k in CONTINUATION_FIELDS]
    for row in rows:
        if (row["schema_version"] != "1.1" or row["purpose"] != "BOOK"
                or row["visibility"] != "traveler_visible" or row["retention"] != "RETAINED"
                or any(type(row[k]) is not int or row[k] < 1 for k in
                       ("sequence", "owner_epoch", "link_revision", "demand_revision"))
                or not knowledge_tokens(row, "event_id", "subject_id", "resource_id", "conversation_id",
                                        "channel_session_id", "channel_identity_id", "identity_grant")):
            return ["invalid_continuation_scope"]
    if (line["channel"] != "line" or call["channel"] != "phone" or reply["channel"] != "phone"
            or type(reply["thread_revision"]) is not int
            or not line["sequence"] < call["sequence"] <= reply["thread_revision"] < reply["sequence"]
            or reply["causation_id"] != call["event_id"]
            or reply["latest_events"] != [line["event_id"], call["event_id"]]):
        return ["invalid_continuation_chain"]
    if (any(call[k] != line[k] for k in ("subject_id", "resource_id"))
            or any(reply[k] != call[k] for k in (*LINK_BINDING, "media_source", "owner_epoch", "owner_id", "link_revision"))
            or call["owner_epoch"] < line["owner_epoch"] or reply["owner_state"] != "AI_ACTIVE"
            or call["session_status"] != "ACTIVE" or call["voice_status"] != "ACTIVE"):
        return ["invalid_continuation_binding"]
    now = expiry(reply["read_at"]) if isinstance(reply["read_at"], str) else None
    if not now or not all(valid_continuation_link(row, now) for row in (line, call)):
        return ["invalid_continuation_identity"]
    lease_end = expiry(reply["lease_expires_at"]) if isinstance(reply["lease_expires_at"], str) else None
    if not lease_end or now >= lease_end or not knowledge_tokens(call, "owner_id"):
        return ["invalid_continuation_lease"]
    tokens = [row[k] for row in (line, call) for k in
              ("channel_session_id", "channel_identity_id", "identity_grant")]
    tokens += [row["identity_link"][k] for row in (line, call) for k in PROOF_IDS]
    tokens += [row["event_id"] for row in rows]
    if (not knowledge_tokens(line, "demand_ref") or set(UCV_REFS) - refs.keys()
            or not knowledge_tokens(refs, *UCV_REFS)
            or call["provider_receipt_ref"] != refs["provider_receipt"]
            or reply["api_log_ref"] != refs["api_log"] or reply["negative_result_ref"] != refs["negative_result"]):
        return ["invalid_continuation_refs"]
    tokens.extend([call["owner_id"], line["subject_id"], line["demand_ref"], *(refs[k] for k in UCV_REFS)])
    if len(set(tokens)) != len(tokens):
        return ["reused_continuation_ref"]
    if (line["confirmed"] is not True or reply["asked_again"] is not False
            or reply["used_demand_ref"] != line["demand_ref"]
            or not line["demand_revision"] == call["demand_revision"] == reply["demand_revision"]):
        return ["invalid_continuation_demand"]
    return []


ISOLATION_REFS = {"Thread": "thread_denial", "dataset": "dataset_denial"}


def check_isolation(events, receipt):
    issues = []
    refs = receipt.get("refs")
    if not isinstance(refs, dict):
        refs = {}
    binding = {k: receipt[k] for k in ("candidate_sha", "environment", "tenant_id",
                                       *shared.BINDING_FIELDS) if k in receipt}
    tokens = [refs.get("negative_result")]
    if events.keys() != ISOLATION_REFS.keys():
        return ["missing_" + name for kind, name in ISOLATION_REFS.items() if kind not in events]
    target = events["Thread"]["read_access"].get("target_tenant_ref")
    for kind, name in ISOLATION_REFS.items():
        event = events[kind]
        access = event["read_access"]
        tenant = access.get("target_tenant_ref")
        resource = access.get("resource_ref")
        if tenant != target or tenant == str(receipt.get("tenant_id")).lower():
            issues.append("invalid_isolation_target")
        if event.get("event_id") != refs.get(name):
            issues.append(name + "_mismatch")
        tokens.extend((resource, refs.get(name)))
        if not exact_snapshot(access, **binding, resource_type=kind, target_tenant_ref=tenant,
                              resource_ref=resource, negative_result_ref=refs.get("negative_result"),
                              outcome="DENIED", leaked_records=0):
            issues.append("invalid_" + name)
    tokens.append(target)
    if (any(not isinstance(t, str) or not IDENTITY_TOKEN.fullmatch(t) for t in tokens)
            or len(set(tokens)) != len(tokens)
            or any(receipt.get(k) in tokens for k in LINKS)):
        issues.append("invalid_isolation_ref")
    return issues


def check_events(key, receipt, simulated):
    issues = []
    for field in LINKS:
        if not shared.present(receipt.get(field)):
            issues.append(f"missing_{field}")
    events = receipt.get("events")
    if not isinstance(events, list) or not events:
        issues.append("missing_events")
        if key == "UCV-AT-001":
            issues.extend(check_continuation({}, {}))
        if key == "UCV-AT-005":
            issues.extend(check_takeover({}, {}))
        if key == "UCV-AT-009":
            issues.append("missing_voice")
            issues.extend(check_media_access({}, receipt))
        if key == "UCV-AT-002":
            issues.extend(check_quotes({}))
        if key == "UCV-AT-003":
            issues.extend(check_reschedule({}, {}))
        if key == "UCV-AT-010":
            issues.extend(check_knowledge({}, receipt))
        if key == "UCV-AT-011":
            issues.extend(check_replay([], receipt.get("refs")))
        if key == "UCV-AT-012":
            issues.extend(check_isolation({}, receipt))
        return issues
    isolation_events = {}
    continuation_events = {}
    identity_events = {}
    handback_events = {}
    knowledge_events = {}
    media_events = {}
    replay_events = []
    reconciliation_events = {}
    transfer_events = {}
    takeover_events = {}
    quote_events = {}
    reschedule_events = {}
    channels = set()
    sessions = {}
    event_ids = set()
    for index, event in enumerate(events):
        prefix = f"events[{index}]."
        if not isinstance(event, dict):
            issues.append(prefix + "invalid_event")
            continue
        for field in LINKS:
            if event.get(field) != receipt.get(field):
                issues.append(prefix + field + "_mismatch")
        epoch = event.get("owner_epoch")
        if type(epoch) is not int or epoch < 0:
            issues.append(prefix + "invalid_owner_epoch")
        channel = event.get("channel")
        if channel not in ("line", "web", "email", "ota", *MEDIA):
            issues.append(prefix + "invalid_channel")
            continue
        allowed_fields = set(EVENT_FIELDS)
        if channel in MEDIA:
            allowed_fields.add("media_source")
        if key == "UCV-AT-001":
            role = event.get("event_type")
            if not isinstance(role, str) or role not in CONTINUATION_FIELDS:
                issues.append(prefix + "invalid_continuation_event")
            else:
                allowed_fields.update(CONTINUATION_SCOPE | CONTINUATION_FIELDS[role])
                if allowed_fields - event.keys():
                    issues.append(prefix + "missing_continuation_field")
                elif role in continuation_events:
                    issues.append("duplicate_" + role)
                else:
                    continuation_events[role] = event
        if key == "UCV-AT-002" and channel in QUOTE_ROLES:
            role = QUOTE_ROLES[channel]
            allowed_fields.add(role)
            if role in event:
                if role in quote_events:
                    issues.append("duplicate_" + role)
                quote_events[role] = event
        if key == "UCV-AT-003":
            role = event.get("event_type")
            if not isinstance(role, str) or role not in RESCHEDULE_FIELDS:
                issues.append(prefix + "invalid_reschedule_event")
            else:
                allowed_fields.update(RESCHEDULE_SCOPE | RESCHEDULE_FIELDS[role])
                if allowed_fields - event.keys():
                    issues.append(prefix + "missing_reschedule_field")
                elif role in reschedule_events:
                    issues.append("duplicate_" + role)
                else:
                    reschedule_events[role] = event
        if key == "UCV-AT-004":
            kind, role = event.get("contact_kind"), event.get("event_type")
            if (not isinstance(kind, str) or kind not in IDENTITY_REFS
                    or not isinstance(role, str) or role not in IDENTITY_FIELDS):
                issues.append(prefix + "invalid_identity_event")
            else:
                allowed_fields.update({"contact_kind", "event_type", *IDENTITY_SCOPE, *IDENTITY_FIELDS[role]})
                if allowed_fields - event.keys():
                    issues.append(prefix + "missing_identity_field")
                if (kind, role) in identity_events:
                    issues.append(prefix + "duplicate_identity_event")
                identity_events[kind, role] = event
        if key == "UCV-AT-006":
            role = event.get("event_type")
            if not isinstance(role, str) or role not in RECONCILIATION_FIELDS:
                issues.append(prefix + "invalid_reconciliation_event")
            else:
                allowed_fields.update({"event_type", "schema_version", "sequence", *RECONCILIATION_FIELDS[role]})
                if role in reconciliation_events:
                    issues.append("duplicate_" + role)
                reconciliation_events[role] = event
        if key == "UCV-AT-005":
            role = event.get("event_type")
            if not isinstance(role, str) or role not in TAKEOVER_FIELDS:
                issues.append(prefix + "invalid_takeover_event")
            else:
                allowed_fields.update(TAKEOVER_SCOPE | TAKEOVER_FIELDS[role])
                if role in takeover_events:
                    issues.append("duplicate_" + role)
                takeover_events[role] = event
        if key == "UCV-AT-007":
            role = event.get("event_type")
            if channel != "phone" or not isinstance(role, str) or role not in TRANSFER_FIELDS:
                issues.append(prefix + "invalid_transfer_event")
            else:
                allowed_fields.update({"event_type", "transfer_id", *TRANSFER_FIELDS[role]})
                if role in transfer_events:
                    issues.append("duplicate_" + role)
                transfer_events[role] = event
        if key == "UCV-AT-008":
            role = event.get("event_type")
            if channel not in MEDIA or not isinstance(role, str) or role not in HANDBACK_FIELDS:
                issues.append(prefix + "invalid_handback_event")
            else:
                allowed_fields.update({"event_type", "sequence", "transfer_id", "reply_owner_epoch",
                                       *HANDBACK_FIELDS[role]})
                if role in handback_events:
                    issues.append("duplicate_" + role)
                handback_events[role] = event
        if key == "UCV-AT-009":
            role = event.get("event_type")
            if channel not in MEDIA or not isinstance(role, str) or role not in MEDIA_ACCESS_FIELDS:
                issues.append(prefix + "invalid_media_access_event")
            else:
                allowed_fields.update({"event_type", *MEDIA_ACCESS_FIELDS[role]})
                if role in media_events:
                    issues.append("duplicate_" + role)
                media_events[role] = event
        if key == "UCV-AT-010":
            role = "voice" if channel in MEDIA else "text"
            allowed_fields.add("knowledge")
            if role == "text":
                allowed_fields.add("transaction")
            if channel == "ota" or role in knowledge_events:
                issues.append(prefix + "invalid_knowledge_channel")
            knowledge_events[role] = event
        if key == "UCV-AT-011":
            role = event.get("event_type")
            if not isinstance(role, str) or role not in REPLAY_FIELDS:
                issues.append(prefix + "invalid_replay_event")
            else:
                allowed_fields.update({"event_type", *REPLAY_FIELDS[role]})
                replay_events.append(event)
        if key == "UCV-AT-012":
            allowed_fields.add("read_access")
            access = event.get("read_access")
            kind = access.get("resource_type") if isinstance(access, dict) else None
            if not isinstance(kind, str) or kind not in ISOLATION_REFS:
                issues.append(prefix + "invalid_isolation_resource")
            elif kind in isolation_events:
                issues.append("duplicate_" + ISOLATION_REFS[kind])
            else:
                isolation_events[kind] = event
        if event.keys() - allowed_fields:
            issues.append(prefix + "unexpected_field")
        channels.add(channel)
        if channel in MEDIA:
            allowed = ("fixture",) if simulated else MEDIA[channel]
            if event.get("media_source") not in allowed:
                issues.append(prefix + "invalid_media_source")
        session = event.get("channel_session_id")
        if not shared.present(session) or sessions.setdefault(session, channel) != channel:
            issues.append(prefix + "invalid_channel_session_id")
        event_id = event.get("event_id")
        if not shared.present(event_id) or event_id in event_ids:
            issues.append(prefix + "invalid_event_id")
        else:
            event_ids.add(event_id)

    if key == "UCV-AT-002":
        issues.extend(check_quotes(quote_events))
    elif key == "UCV-AT-003":
        refs = receipt.get("refs")
        issues.extend(check_reschedule(reschedule_events, refs if isinstance(refs, dict) else {}))
    elif key == "UCV-AT-001":
        refs = receipt.get("refs")
        issues.extend(check_continuation(continuation_events, refs if isinstance(refs, dict) else {}))
    elif key == "UCV-AT-004":
        refs = receipt.get("refs")
        issues.extend(check_identity(identity_events, refs if isinstance(refs, dict) else {}))
    elif key == "UCV-AT-006":
        refs = receipt.get("refs")
        issues.extend(check_reconciliation(reconciliation_events, refs if isinstance(refs, dict) else {}))
    elif key == "UCV-AT-010":
        issues.extend(check_knowledge(knowledge_events, receipt))
    elif key == "UCV-AT-005":
        refs = receipt.get("refs")
        issues.extend(check_takeover(takeover_events, refs if isinstance(refs, dict) else {}))
    elif key == "UCV-AT-007":
        issues.extend(check_transfer(transfer_events, receipt.get("refs")))
    elif key == "UCV-AT-008":
        refs = receipt.get("refs")
        issues.extend(check_handback(handback_events, refs if isinstance(refs, dict) else {}))
    elif key == "UCV-AT-009":
        if not channels.intersection(MEDIA):
            issues.append("missing_voice")
        issues.extend(check_media_access(media_events, receipt))
    elif key == "UCV-AT-011":
        issues.extend(check_replay(replay_events, receipt.get("refs")))
    elif key == "UCV-AT-012":
        issues.extend(check_isolation(isolation_events, receipt))
    return issues


INVENTORY_BINDING = ("candidate_sha", "tenant_id", "environment", "assessment_id")
SNAPSHOT_FIELDS = {field.name for field in fields(RetirementEvidence)}


def check_retirement(row, data):
    decision = data.get("retirement_decision")
    if decision == "KEEP_LEGACY":
        if "deployment_inventory" in row or {"assessment_id", "snapshots"} & data.keys():
            return ["conflicting_retirement_evidence"]
        return []
    if decision != "REQUEST_REVIEW":
        return ["invalid_retirement_decision" if decision is not None else "missing_retirement_decision"]

    inventory = row.get("deployment_inventory")
    if not isinstance(inventory, dict):
        return ["missing_deployment_inventory"]
    issues = []
    if inventory.keys() - {*INVENTORY_BINDING, "channels"}:
        issues.append("deployment_inventory.unexpected_field")
    for field in INVENTORY_BINDING:
        value = inventory.get(field)
        if not shared.present(value) or value != data.get(field):
            issues.append(f"deployment_inventory.{field}_mismatch")
    channels = inventory.get("channels")
    if not isinstance(channels, list):
        issues.append("invalid_channels")
    snapshots = data.get("snapshots")
    if not isinstance(snapshots, list):
        issues.append("missing_snapshots")
    if issues:
        return issues

    evidence = []
    for index, snapshot in enumerate(snapshots):
        if not isinstance(snapshot, dict) or not {"tenant_id", "channel", "assessment_id"} <= snapshot.keys():
            issues.append(f"snapshots[{index}].invalid_scope")
        elif snapshot.keys() - SNAPSHOT_FIELDS:
            issues.append(f"snapshots[{index}].unexpected_field")
        else:
            evidence.append(RetirementEvidence(**snapshot))
    expected = [(inventory["tenant_id"], channel, inventory["assessment_id"])
                for channel in channels]
    review = assess_retirement_inventory(evidence, expected=expected)
    if not review.ready_for_review:
        issues.extend(review.blockers)
        for index, (_, group) in enumerate(review.groups):
            issues.extend(f"groups[{index}].{reason}" for reason in group.blockers)
    return issues


# agent.run_turn 的交易操作與唯讀工具，notification.send 取自 fulfillment 的通知任務。
BOOKING_WRITES = {"book", "aftercare.reschedule", "aftercare.cancel"}
CHANNEL_WRITES = {*BOOKING_WRITES, "aftercare.refund", "notification.send"}
CUSTOMER_OPERATIONS = {*BOOKING_WRITES, "aftercare.refund", "quote.lookup", "receipt.lookup"}
CHANNEL_OPERATIONS = {
    "line": CUSTOMER_OPERATIONS, "web": CUSTOMER_OPERATIONS, "email": CUSTOMER_OPERATIONS,
    "pms": {*BOOKING_WRITES, "quote.lookup"}, "notification": {"notification.send"},
    "payment": {"aftercare.refund", "receipt.lookup"}, "ota": CUSTOMER_OPERATIONS,
}
# 各情境可用的操作、終態與實際寫入派送次數。
CHANNEL_SCENARIOS = {
    "quote": ({"quote.lookup"}, ("SUCCEEDED",), (0,)),
    "book": ({"book"}, ("SUCCEEDED",), (1,)),
    "reschedule": ({"aftercare.reschedule"}, ("SUCCEEDED",), (1,)),
    "cancel": ({"aftercare.cancel"}, ("SUCCEEDED",), (1,)),
    "refund_lookup": ({"receipt.lookup"}, ("SUCCEEDED", "FAILED"), (0,)),
    "revoked": (CHANNEL_WRITES, ("FAILED",), (0,)),
    "rate_limited": (CHANNEL_WRITES, ("FAILED",), (0, 1)),
    "partial": (CHANNEL_WRITES, ("PARTIAL",), (1,)),
    "refund": ({"aftercare.refund"}, ("SUCCEEDED", "PENDING", "UNKNOWN"), (1,)),
    "notify": ({"notification.send"}, ("SUCCEEDED",), (1,)),
}
SUPPORTING_SCENARIOS = {"refund", "notify"}
CHANNEL_BINDING = ("tenant_id", "environment", "run_id", "candidate_sha", "data_source")
CHANNEL_FIELDS = {*CHANNEL_BINDING, "receipt_ref", "source", "source_ref", "scenario", "operation",
                  "account_id", "authorization", "business_key", "request_hash", "dispatch_count", "result"}
RESULT_FIELDS = {kind.status: {field.name for field in fields(kind)}
                 - {"data", "message", "source_revision", "next_check_at"}
                 for kind in (Succeeded, Pending, Unknown, Failed)}


def channel_time(value):
    return expiry(value) if shared.present(value) else None


def valid_channel_result(value):
    """依 OperationResult 的欄位與語意核對單一結果，識別碼是否重用由呼叫處判定。"""
    status = value.get("status") if isinstance(value, dict) else None
    if not isinstance(status, str) or value.keys() != RESULT_FIELDS.get(status):
        return False
    if channel_time(value["observed_at"]) is None:
        return False
    if any(k in value and (not isinstance(value[k], str) or not re.fullmatch("[A-Z][A-Z0-9_]{0,99}", value[k]))
           for k in ("code", "reason_code", "pending_reason")):
        return False
    tokens = [k for k in ("external_reference", "reconciliation_token", "dispatch_evidence_ref",
                          "compensation_ref") if k in value]
    if status == "UNKNOWN" and value["external_reference"] is None:
        tokens.remove("external_reference")
    if status == "FAILED":
        disposition = value["side_effect_disposition"]
        if type(value["retryable"]) is not bool or disposition not in list(SideEffectDisposition):
            return False
        if disposition == SideEffectDisposition.NOT_APPLIED:
            if value["compensation_ref"] is not None:
                return False
            tokens.remove("compensation_ref")
    proofs = value.get("evidence_refs", [value.get("dispatch_evidence_ref")])
    return (knowledge_tokens(value, *tokens) and isinstance(proofs, list) and bool(proofs)
            and all(isinstance(ref, str) and IDENTITY_TOKEN.fullmatch(ref) for ref in proofs))


def channel_results(operation):
    """回傳該筆操作的所有 OperationResult 摘錄，格式不符時回傳 None。"""
    result = operation["result"]
    if operation["scenario"] != "partial":
        return [result] if valid_channel_result(result) else None
    if not knowledge_projection(result, ("completed", "incomplete"), status="PARTIAL"):
        return None
    results = []
    for group, status in (("completed", "SUCCEEDED"), ("incomplete", "FAILED")):
        items = result[group]
        if not isinstance(items, list) or not items:
            return None
        for item in items:
            if (not knowledge_projection(item, ("item_ref", "result"))
                    or not knowledge_tokens(item, "item_ref") or not valid_channel_result(item["result"])
                    or item["result"]["status"] != status):
                return None
            results.append(item["result"])
    return results


def check_channel_operation(row, receipt, source_ref, authorization_ref):
    """核對單筆操作自身的綁定、授權、結果與次數。"""
    source, scenario, operation = row["source"], row["scenario"], row["operation"]
    issues = [field + "_mismatch" for field in CHANNEL_BINDING if row[field] != receipt.get(field)]
    allowed, statuses, counts = CHANNEL_SCENARIOS[scenario]
    if (not isinstance(operation, str) or operation not in allowed
            or operation not in CHANNEL_OPERATIONS[source]):
        issues.append("unsupported_operation")
    if not knowledge_tokens(row, "receipt_ref", "account_id"):
        issues.append("invalid_operation_ref")
    if row["source_ref"] != source_ref:
        issues.append("source_ref_mismatch")
    if type(row["dispatch_count"]) is not int or row["dispatch_count"] not in counts:
        issues.append("invalid_dispatch_count")
    key, digest = row["business_key"], row["request_hash"]
    if scenario == "quote":
        if key is not None or digest is not None:
            issues.append("invalid_business_key")
    else:
        if not isinstance(key, str) or len(key) > 200 or not BUSINESS_KEY.fullmatch(key):
            issues.append("invalid_business_key")
        if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
            issues.append("invalid_request_hash")

    results = channel_results(row)
    if results is None or row["result"]["status"] not in statuses:
        issues.append("invalid_result")
        results = None
    elif scenario in ("revoked", "rate_limited"):
        limited = scenario == "rate_limited"
        if not knowledge_projection(
            row["result"], ("evidence_refs", "observed_at"), status="FAILED",
            code="RATE_LIMITED" if limited else "AUTHORIZATION_REVOKED", retryable=limited,
            side_effect_disposition="NOT_APPLIED", compensation_ref=None,
        ):
            issues.append("invalid_result")

    proof = row["authorization"]
    state = AuthorizationState.REVOKED if scenario == "revoked" else AuthorizationState.ACTIVE
    if not knowledge_projection(
        proof, ("authorization_ref", "checked_at", "revoked_at"), evidence_ref=authorization_ref,
        source=source, account_id=row["account_id"], operation=operation, tenant_id=receipt.get("tenant_id"),
        environment=receipt.get("environment"), state=state.value,
    ) or not knowledge_tokens(proof, "authorization_ref"):
        issues.append("invalid_authorization")
    else:
        checked, revoked = channel_time(proof["checked_at"]), channel_time(proof["revoked_at"])
        if (checked is None or (results and any(checked > expiry(r["observed_at"]) for r in results))
                or (revoked is None or revoked > checked if scenario == "revoked"
                    else proof["revoked_at"] is not None)):
            issues.append("invalid_authorization_time")
    return issues


def reused_channel_refs(rows, claims):
    """claims 記錄各識別碼的歸屬。歸屬不同即為重用，回傳發生重用的操作序號。"""
    reused = []
    for index, row in rows.items():
        proof = row["authorization"]
        chain = ("operation", row["business_key"] or index)
        owned = [(row["account_id"], "account"),
                 (proof["authorization_ref"], ("authorization", row["source"], row["account_id"], row["operation"]))]
        single = [row["receipt_ref"]]
        for result in channel_results(row):
            owned.extend((result[k], chain) for k in ("external_reference", "reconciliation_token")
                         if result.get(k) is not None)
            single.extend(result.get("evidence_refs", []))
            single.extend(result[k] for k in ("dispatch_evidence_ref", "compensation_ref")
                          if result.get(k) is not None)
        if row["scenario"] == "partial":
            single.extend(item["item_ref"] for k in ("completed", "incomplete") for item in row["result"][k])
        owned.extend((token, (index, position)) for position, token in enumerate(single))
        if any([claims.setdefault(token, owner) != owner for token, owner in owned]):
            reused.append(index)
    return reused


def check_channel_links(rows):
    """核對跨操作關係，包括業務鍵、撤權後的操作，以及退款查核與原退款。"""
    issues = []
    keys = set()
    refunds = {row["receipt_ref"]: row for row in rows.values() if row["scenario"] == "refund"}
    revoked = {row["authorization"]["authorization_ref"]: expiry(row["authorization"]["revoked_at"])
               for row in rows.values() if row["scenario"] == "revoked"}
    settled = set()
    for index, row in rows.items():
        prefix = f"operations[{index}]."
        key = row["business_key"]
        limit = revoked.get(row["authorization"]["authorization_ref"])
        if row["scenario"] != "revoked" and limit is not None and any(
                expiry(result["observed_at"]) >= limit for result in channel_results(row)):
            issues.append(prefix + "operation_after_revocation")
        if row["scenario"] == "refund_lookup":
            original = refunds.get(row["original_receipt_ref"]) if isinstance(
                row["original_receipt_ref"], str) else None
            if original is None:
                issues.append(prefix + "missing_original_refund")
                continue
            settled.add(original["receipt_ref"])
            result, prior = row["result"], original["result"]
            if (key != original["business_key"] or row["request_hash"] != original["request_hash"]
                    or (row["source"] == original["source"] and row["account_id"] != original["account_id"])
                    or expiry(result["observed_at"]) <= expiry(prior["observed_at"])):
                issues.append(prefix + "original_refund_mismatch")
            # 可重試的失敗只表示本次未查明。原退款已成功時，查核須讀回同一筆結果。
            if (result["status"] == "FAILED" and result["retryable"]) or (
                    prior["status"] == "SUCCEEDED" and (
                        result["status"] != "SUCCEEDED"
                        or result["external_reference"] != prior["external_reference"])):
                issues.append(prefix + "invalid_refund_lookup_result")
        elif key is not None:
            if key in keys:
                issues.append(prefix + "duplicate_business_key")
            keys.add(key)
    issues.extend(f"operations[{index}].unreconciled_refund" for index, row in rows.items()
                  if row["scenario"] == "refund" and row["result"]["status"] != "SUCCEEDED"
                  and row["receipt_ref"] not in settled)
    return issues


def check_channels(receipt, refs):
    report = receipt.get("channel_operations")
    if report is None:
        return ["missing_channel_operations"]
    if (not isinstance(report, dict) or report.keys() != {"operations", "ota"}
            or not isinstance(report["operations"], list)):
        return ["invalid_channel_operations"]
    issues = []
    required = REQUIRED_REFS["real_channels"]
    links = {source: (refs.get(source), refs.get("authorization")) for source in required[1:]}
    named = {name: refs[name] for name in required if name in refs}
    ota = report["ota"]
    applicable = ota.get("applicable") if isinstance(ota, dict) else None
    ota_refs = ("authorization_ref", "receipt_ref") if applicable is True else ("reason_ref",)
    if (type(applicable) is not bool or not knowledge_projection(ota, ota_refs, applicable=applicable)
            or not knowledge_tokens(ota, *ota_refs)):
        issues.append("invalid_ota")
    else:
        named.update({"ota." + k: ota[k] for k in ota_refs})
        if applicable:
            links["ota"] = (ota["receipt_ref"], ota["authorization_ref"])
    if not knowledge_tokens(named, *named) or len(set(named.values())) != len(named):
        issues.append("invalid_channel_ref")

    seen = set()
    valid = {}
    for index, row in enumerate(report["operations"]):
        prefix = f"operations[{index}]."
        if not isinstance(row, dict):
            issues.append(prefix + "invalid_operation")
            continue
        source, scenario = row.get("source"), row.get("scenario")
        if not isinstance(source, str) or source not in CHANNEL_OPERATIONS:
            issues.append(prefix + "invalid_source")
            continue
        if not isinstance(scenario, str) or scenario not in CHANNEL_SCENARIOS:
            issues.append(prefix + "invalid_scenario")
            continue
        if (source, scenario) in seen:
            issues.append(f"duplicate_operation_{source}.{scenario}")
        seen.add((source, scenario))
        if source == "ota" and applicable is not True:
            issues.append(prefix + "conflicting_ota_operation")
            continue
        expected = CHANNEL_FIELDS | ({"original_receipt_ref"} if scenario == "refund_lookup" else set())
        problems = ["missing_" + field for field in sorted(expected - row.keys())]
        if row.keys() - expected:
            problems.append("unexpected_field")
        if not expected - row.keys():
            problems.extend(check_channel_operation(row, receipt, *links.get(source, (None, None))))
        if not problems:
            valid[index] = row
        issues.extend(prefix + problem for problem in problems)
    sources = {source for source, _ in seen}
    issues.extend("missing_source_" + source for source in links if source not in sources)
    scenarios = {scenario for _, scenario in seen}
    issues.extend("missing_scenario_" + scenario for scenario in CHANNEL_SCENARIOS
                  if scenario not in scenarios | SUPPORTING_SCENARIOS)
    claims = {token: name for name, token in named.items() if isinstance(token, str)}
    issues.extend(f"operations[{index}].reused_ref" for index in reused_channel_refs(valid, claims))
    # 缺項或格式不符的操作已列為缺件，跨操作關係只在每筆都可解讀時判定。
    if len(valid) == len(report["operations"]):
        issues.extend(check_channel_links(valid))
    return issues


# 語音情境的欄位規則。NEW 為本步首次出現的識別碼，LINK 為須對回其他欄位的引用，
# SCOPED 為 travel 命名空間內可共用的代碼，tuple 列出允許的固定值。
NEW, LINK, SCOPED, COUNT, TIME, KEY, HASH = (
    "NEW", "LINK", "SCOPED", "COUNT", "TIME", "KEY", "HASH")
GATEWAY_STEP = dict(owner_epoch=COUNT, generation=COUNT)
LEASE_STEP = dict(local_transfer_id=LINK, reply_owner_epoch=COUNT)
MEDIA_INPUT = dict(GATEWAY_STEP, kind=("input_transcript",), item_id=NEW, turn_id=NEW,
                   status=("FINAL", "CONFIRMED"), demand_revision=COUNT)
MEDIA_REPLY = dict(GATEWAY_STEP, kind=("playback_confirmed",), response_id=NEW, playback_generation=COUNT,
                   confirmed_audio_ms=COUNT, outcome=("completed",))
AUDIO_DENIAL = dict(kind=("timeline_projection",), playable=(False,), audio_ref=(None,))
# TravelGateway._execute 將 ToolResult 狀態投影為閘道結果。首次派送不回傳 ACCEPTED。
TOOL_OUTCOMES = {"PENDING": "pending", "UNKNOWN": "unknown", "SUCCEEDED": "ok", "FAILED": "rejected"}
WRITE_TOOLS = tuple(PROPOSAL_TOOL_BY_OPERATION.values())
RECEIPT_STEP = dict(GATEWAY_STEP, kind=("tool_proposal",), call_id=NEW, outcome=tuple(TOOL_OUTCOMES.values()),
                    task_id=LINK, business_key=KEY, request_hash=HASH)
MEDIA_SCENARIOS = {
    "dialogue": {"first_input": MEDIA_INPUT, "first_reply": MEDIA_REPLY,
                 "second_input": MEDIA_INPUT, "second_reply": MEDIA_REPLY},
    "barge_in": {
        "playing": dict(GATEWAY_STEP, kind=("response_started",), response_id=NEW, playback_generation=COUNT),
        "interrupted": dict(GATEWAY_STEP, kind=("barge_in_truncated",), previous_response_id=LINK,
                            previous_generation=COUNT, new_generation=COUNT),
        "corrected": dict(GATEWAY_STEP, kind=("CORRECTED",), prior_demand_revision=COUNT, demand_revision=COUNT),
        "corrected_input": MEDIA_INPUT, "reply": MEDIA_REPLY},
    "tool_result": {
        "input": MEDIA_INPUT,
        "result": dict(GATEWAY_STEP, kind=("tool_proposal",), call_id=NEW, item_id=LINK, turn_id=LINK,
                       tool=("quote.lookup", "knowledge.search"), outcome=("ok",), operation_ref=(None,),
                       receipt_id=(None,)),
        "reply": MEDIA_REPLY},
    "reconnect": {
        "original": dict(RECEIPT_STEP, item_id=NEW, turn_id=NEW, tool=WRITE_TOOLS, status=tuple(TOOL_OUTCOMES),
                         receipt_id=NEW, operation_ref=LINK, task_id=NEW),
        "disconnected": dict(GATEWAY_STEP, kind=("disconnected", "reconnecting"), write_dispatch_count=(1,)),
        "resumed": dict(GATEWAY_STEP, kind=("reconnected",), challenge_id=NEW),
        "lookup_input": MEDIA_INPUT,
        "lookup": dict(RECEIPT_STEP, item_id=LINK, turn_id=LINK, tool=("receipt.lookup",),
                       status=("SUCCEEDED", "FAILED"), receipt_id=LINK, operation_ref=(None,),
                       original_receipt_ref=LINK, write_dispatch_count=(1,))},
    "transfer_no_agent": {
        "requested": dict(GATEWAY_STEP, kind=("transfer_requested",), transfer_id=NEW, target_queue=SCOPED,
                          state=("REQUESTED",)),
        "failed": dict(GATEWAY_STEP, kind=("transfer_failed_no_agent",), transfer_id=LINK, local_transfer_id=NEW,
                       state=("FAILED_NO_AGENT",), connected_evidence_ref=(None,), followup_preserved=(True,),
                       reason=("TRANSFER_FAILED",))},
    "transfer_connected": {
        "requested": dict(GATEWAY_STEP, kind=("transfer_requested",), transfer_id=NEW, target_queue=SCOPED,
                          state=("REQUESTED",)),
        "ringing": dict(GATEWAY_STEP, kind=("transfer_ringing",), transfer_id=LINK, state=("RINGING",),
                        connected_evidence_ref=(None,)),
        "connected": dict(GATEWAY_STEP, kind=("transfer_bridged_connected",), transfer_id=LINK,
                          local_transfer_id=NEW, state=("BRIDGED_CONNECTED",), connected_evidence_ref=NEW,
                          followup_preserved=(False,), ownership=("TRANSFERRED",)),
        "claim": dict(LEASE_STEP, kind=("CLAIM",), source=("PBX",), outcome=("BRIDGED",), state=("HUMAN_ACTIVE",),
                      actor_id=LINK, prior_ai_ref=LINK, accepted_evidence_ref=NEW, connected_evidence_ref=LINK)},
    "handback": {
        "returned": dict(LEASE_STEP, kind=("RETURN",), state=("AI_RESUME_PENDING",), actor_id=LINK,
                         claim_event_id=LINK, connected_evidence_ref=LINK),
        "resumed": dict(LEASE_STEP, kind=("RESUME",), state=("AI_ACTIVE",), actor_id=LINK),
        "released": dict(GATEWAY_STEP, kind=("human_owner_released",), transfer_id=LINK, human_actor_ref=LINK,
                         refreshed_state_ref=LINK)},
    "recording": {
        "notice": dict(kind=("NOTICE_GIVEN",), consent_id=NEW, notice_ref=SCOPED, notice_played_evidence_ref=NEW,
                       recording_status=("NOTICE_GIVEN",), recording_active=(False,)),
        "granted": dict(kind=("GRANTED",), consent_id=LINK, channel_proof=("DTMF", "SPOKEN_ATTESTATION"),
                        policy_permitted=(True,), recording_status=("RECORDING",), recording_active=(True,),
                        manifest_ref=NEW),
        "audio_denied": dict(AUDIO_DENIAL, consent_id=LINK, recording_status=("RECORDING",), consent_revoked=(False,),
                             viewer_kind=("EMPLOYEE",), can_play_audio=(False,), access_status=("DENIED",)),
        "revoked": dict(kind=("REVOKED",), consent_id=LINK, recording_status=("REDACTED",),
                        recording_active=(False,), manifest_ref=(None,), live_voice_allowed=(True,)),
        "audio_revoked": dict(AUDIO_DENIAL, consent_id=LINK, recording_status=("REDACTED",),
                              recording_active=(False,), consent_revoked=(True,), access_status=("REDACTED",))},
    "permission": {
        "rejected": dict(GATEWAY_STEP, kind=("tool_proposal",), call_id=NEW, tool=WRITE_TOOLS,
                         error=("PermissionError",), write_dispatch_count=(0,))},
}
MEDIA_EVIDENCE = {
    "tool_result": "travel_api", "reconnect": "travel_api", "permission": "travel_api",
    "transfer_no_agent": "handoff", "transfer_connected": "handoff", "handback": "handoff",
    "recording": "consent",
}
# 從該步起閘道版本加一，其餘步驟沿用同一版本。
MEDIA_VERSION_CHANGES = {("transfer_connected", "owner_epoch"): "connected", ("reconnect", "generation"): "resumed"}
MEDIA_TRANSPORTS = {"phone": ("SIP_TRUNK", "PBX_ARI_EXTERNAL_MEDIA"), "webrtc": ("WEBRTC",)}
MEDIA_FIELDS = {*CHANNEL_BINDING, "gateway_sha", "receipt_ref", "source", "source_ref", "evidence_ref", "scenario",
                "catalog_id", "transport", "verification_tier", "media_source", "session_id", "thread_id",
                "case_id", "authorization", "events"}


def valid_media_field(rule, value):
    if isinstance(rule, tuple):
        return any(type(value) is type(fixed) and value == fixed for fixed in rule)
    if rule == COUNT:
        return type(value) is int and value > 0
    if rule == TIME:
        return channel_time(value) is not None
    if not isinstance(value, str):
        return False
    if rule == KEY:
        return len(value) <= 200 and bool(BUSINESS_KEY.fullmatch(value))
    if rule == HASH:
        return bool(re.fullmatch("[0-9a-f]{64}", value))
    if rule == SCOPED:
        return value.startswith("travel:") and bool(IDENTITY_TOKEN.fullmatch(value[len("travel:"):]))
    return bool(IDENTITY_TOKEN.fullmatch(value))


def check_media_steps(scenario, events):
    """逐步核對必備步驟與欄位，固定值不符時直接指出欄位。"""
    steps = MEDIA_SCENARIOS[scenario]
    if not isinstance(events, dict):
        return ["invalid_events"]
    issues = ["missing_event_" + step for step in steps if step not in events]
    if events.keys() - steps.keys():
        issues.append("unexpected_event")
    for step, rules in steps.items():
        if step not in events:
            continue
        event = events[step]
        if not isinstance(event, dict):
            issues.append("invalid_event_" + step)
            continue
        rules = dict(rules, event_id=NEW, occurred_at=TIME)
        if event.keys() - rules.keys():
            issues.append(step + ".unexpected_field")
        for field, rule in rules.items():
            if field not in event:
                issues.append(f"{step}.missing_{field}")
            elif not valid_media_field(rule, event[field]):
                issues.append(f"{step}.invalid_{field}")
    return issues


def check_media_relations(scenario, events):
    """核對同一情境內各步的先後、版本與引用。"""
    issues = []
    steps = [step for step in events if step != "claim"]
    times = [expiry(events[step]["occurred_at"]) for step in MEDIA_SCENARIOS[scenario] if step in steps]
    if times != sorted(times) or (
            "claim" in events and expiry(events["claim"]["occurred_at"]) < expiry(events["ringing"]["occurred_at"])):
        issues.append("invalid_event_order")
    for field in GATEWAY_STEP:
        change = MEDIA_VERSION_CHANGES.get((scenario, field))
        expected = None
        for step in MEDIA_SCENARIOS[scenario]:
            if field not in events[step]:
                continue
            expected = events[step][field] if expected is None else expected + (step == change)
            if events[step][field] != expected:
                issues.append(f"{step}.invalid_{field}")

    def linked(left, right, *names):
        return all(events[left][name] == events[right][name] for name in names)

    if scenario == "dialogue":
        first, second = events["first_reply"], events["second_reply"]
        if (events["second_input"]["demand_revision"] < events["first_input"]["demand_revision"]
                or second["playback_generation"] < first["playback_generation"]):
            issues.append("invalid_dialogue_version")
    elif scenario == "barge_in":
        playing, cut, corrected = events["playing"], events["interrupted"], events["corrected"]
        if (cut["previous_response_id"] != playing["response_id"]
                or cut["previous_generation"] != playing["playback_generation"]
                or cut["new_generation"] != cut["previous_generation"] + 1
                or events["reply"]["playback_generation"] < cut["new_generation"]):
            issues.append("invalid_interruption")
        if (corrected["demand_revision"] != corrected["prior_demand_revision"] + 1
                or not linked("corrected", "corrected_input", "demand_revision")):
            issues.append("invalid_correction")
    elif scenario == "tool_result":
        if not linked("input", "result", "item_id", "turn_id"):
            issues.append("tool_turn_mismatch")
    elif scenario == "reconnect":
        original, lookup = events["original"], events["lookup"]
        if not linked("lookup_input", "lookup", "item_id", "turn_id"):
            issues.append("tool_turn_mismatch")
        if any(event["outcome"] != TOOL_OUTCOMES[event["status"]] for event in (original, lookup)):
            issues.append("invalid_tool_outcome")
        if (original["operation_ref"] != original["receipt_id"]
                or lookup["original_receipt_ref"] != original["receipt_id"]
                or not linked("original", "lookup", "task_id", "business_key", "request_hash")):
            issues.append("original_receipt_mismatch")
        # 終態只能讀回同一筆收據。未決操作取得終態時，查核會另產生收據。
        same = lookup["receipt_id"] == original["receipt_id"]
        if same != (original["status"] in ("SUCCEEDED", "FAILED")) or (
                same and lookup["status"] != original["status"]):
            issues.append("invalid_lookup_result")
    elif scenario in ("transfer_no_agent", "transfer_connected"):
        if any(event.get("transfer_id", events["requested"]["transfer_id"]) != events["requested"]["transfer_id"]
               for event in events.values()):
            issues.append("transfer_id_mismatch")
        if "claim" in events and not linked("connected", "claim", "local_transfer_id", "connected_evidence_ref"):
            issues.append("invalid_human_claim")
    elif scenario == "handback":
        if (events["released"]["refreshed_state_ref"] != events["resumed"]["event_id"]
                or events["resumed"]["reply_owner_epoch"] != events["returned"]["reply_owner_epoch"] + 1):
            issues.append("invalid_ai_resume")
    elif scenario == "recording":
        if any(event["consent_id"] != events["notice"]["consent_id"] for event in events.values()):
            issues.append("consent_id_mismatch")
    return issues


def check_media_authorization(row, tenant):
    """核對撥測當下的身分授權。撤權情境須先撤銷再查核，其餘情境整段都在有效期內。"""
    proof = row["authorization"]
    revoked = row["scenario"] == "permission"
    dates = ("verified_at", "challenge_expiry", "expires_at", "checked_at")
    if not knowledge_projection(
        proof, ("identity_grant_id", "subject_id", "revoked_at", *dates), tenant_id=tenant,
        session_id=row["session_id"], case_id=row["case_id"], link_status="REVOKED" if revoked else "VERIFIED",
    ) or not knowledge_tokens(proof, "identity_grant_id", "subject_id"):
        return ["invalid_authorization"]
    times = [channel_time(proof[field]) for field in dates]
    limit = channel_time(proof["revoked_at"])
    if not all(times) or (limit is None if revoked else proof["revoked_at"] is not None):
        return ["invalid_authorization_time"]
    verified, challenge_expiry, expires, checked = times
    events = [expiry(event["occurred_at"]) for event in row["events"].values()]
    if (not verified < challenge_expiry or not verified <= checked <= min(events) or max(events) >= expires
            or (revoked and not verified <= limit <= checked)):
        return ["invalid_authorization_time"]
    return []


def check_media_scenario(row, receipt, refs, simulated):
    """核對單筆情境自身的綁定、來源、步驟與授權。"""
    source, scenario = row["source"], row["scenario"]
    issues = [field + "_mismatch" for field in CHANNEL_BINDING if row[field] != receipt.get(field)]
    for field, expected in (
        ("gateway_sha", refs.get("gateway_sha")), ("source_ref", refs.get(source)),
        ("evidence_ref", refs.get(MEDIA_EVIDENCE.get(scenario, source))),
        ("media_source", receipt.get(source + "_source")),
    ):
        if row[field] != expected:
            issues.append(field + "_mismatch")
    if row["catalog_id"] != "travel":
        issues.append("invalid_catalog")
    if row["transport"] not in MEDIA_TRANSPORTS[source]:
        issues.append("invalid_transport")
    if row["verification_tier"] not in (
            ("LOOPBACK_SIMULATION", "CONTRACT_UNIT") if simulated else ("REAL_MEDIA_CARRIER",)):
        issues.append("invalid_verification_tier")
    if not knowledge_tokens(row, "receipt_ref", "session_id", "thread_id", "case_id"):
        issues.append("invalid_scenario_ref")
    problems = check_media_steps(scenario, row["events"])
    if problems:
        return issues + problems
    issues.extend(check_media_relations(scenario, row["events"]))
    issues.extend(check_media_authorization(row, receipt.get("tenant_id")))
    return issues


def reused_media_refs(rows, claims):
    """沿用 claims 記錄各識別碼的歸屬，回傳歸屬不同的情境序號。"""
    reused = []
    for index, row in rows.items():
        proof, events = row["authorization"], row["events"]
        session = ("session", row["source"], row["transport"], row["thread_id"], row["case_id"])
        owned = [(row["receipt_ref"], (index, "receipt_ref")), (row["session_id"], session),
                 (row["thread_id"], "thread"), (row["case_id"], "case"), (proof["subject_id"], "subject"),
                 (proof["identity_grant_id"], ("grant", row["session_id"], proof["subject_id"]))]
        for step, rules in MEDIA_SCENARIOS[row["scenario"]].items():
            event = events[step]
            owned.extend((event[field], (index, step, field)) for field, rule in rules.items() if rule == NEW)
            owned.append((event["event_id"], (index, step, "event_id")))
        if "claim" in events:
            owned.extend([(events["claim"]["actor_id"], "human"), (events["claim"]["prior_ai_ref"], "assistant")])
        if row["scenario"] == "reconnect":
            original, lookup = events["original"], events["lookup"]
            owned.append((original["business_key"], (index, "business_key")))
            if lookup["receipt_id"] != original["receipt_id"]:
                owned.append((lookup["receipt_id"], (index, "lookup", "receipt_id")))
        if any([claims.setdefault(token, owner) != owner for token, owner in owned]):
            reused.append(index)
    return reused


def check_media_links(rows):
    """核對跨情境關係，包括交還所屬的接通、撤權後的事件，以及同一會話的控制權版本。"""
    issues = []
    bridges = {row["source"]: row for row in rows.values() if row["scenario"] == "transfer_connected"}
    limits = {row["authorization"]["identity_grant_id"]: expiry(row["authorization"]["revoked_at"])
              for row in rows.values() if row["scenario"] == "permission"}
    human = {(row["session_id"], row["events"]["connected"]["owner_epoch"]) for row in bridges.values()}
    versions = {}
    for index, row in rows.items():
        prefix = f"media_scenarios[{index}]."
        scenario, events = row["scenario"], row["events"]
        limit = limits.get(row["authorization"]["identity_grant_id"])
        if scenario != "permission" and limit is not None and any(
                expiry(event["occurred_at"]) >= limit for event in events.values()):
            issues.append(prefix + "event_after_revocation")
        steps = [event for event in events.values() if "owner_epoch" in event]
        if scenario != "transfer_connected" and any(
                (row["session_id"], event["owner_epoch"]) in human for event in steps):
            issues.append(prefix + "human_controlled_session")
        versions.setdefault(row["session_id"], []).extend(
            (expiry(event["occurred_at"]), event["owner_epoch"], event["generation"], index) for event in steps)
        bridge = bridges.get(row["source"])
        if scenario != "handback" or bridge is None:
            continue
        connected, claim = bridge["events"]["connected"], bridge["events"]["claim"]
        returned, resumed, released = (events[step] for step in MEDIA_SCENARIOS["handback"])
        if (any(row[k] != bridge[k] for k in ("session_id", "thread_id", "case_id"))
                or released["transfer_id"] != connected["transfer_id"]
                or any(step["local_transfer_id"] != connected["local_transfer_id"] for step in (returned, resumed))
                or returned["connected_evidence_ref"] != connected["connected_evidence_ref"]
                or returned["claim_event_id"] != claim["event_id"]
                or any(actor != claim["actor_id"] for actor in (returned["actor_id"], released["human_actor_ref"]))
                or resumed["actor_id"] != claim["prior_ai_ref"]
                or returned["reply_owner_epoch"] != claim["reply_owner_epoch"] + 1
                or released["owner_epoch"] != connected["owner_epoch"] + 1
                or expiry(returned["occurred_at"]) < max(
                    expiry(connected["occurred_at"]), expiry(claim["occurred_at"]))):
            issues.append(prefix + "connected_transfer_mismatch")
    for history in versions.values():
        history.sort()
        issues.extend(f"media_scenarios[{later[3]}].stale_session_version"
                      for earlier, later in zip(history, history[1:])
                      if later[1] < earlier[1] or later[2] < earlier[2])
    return issues


def check_native_media(receipt, refs, simulated):
    issues = []
    gateway = refs.get("gateway_sha")
    if not shared.present(gateway) or not re.fullmatch("[0-9a-f]{40}", gateway):
        issues.append("invalid_gateway_sha")
    for source, allowed in MEDIA.items():
        if receipt.get(source + "_source") not in (("fixture",) if simulated else allowed):
            issues.append(f"invalid_{source}_source")
    named = {name: refs[name] for name in REQUIRED_REFS["native_voice_media"][1:] if name in refs}
    if not knowledge_tokens(named, *named) or len(set(named.values())) != len(named):
        issues.append("invalid_media_ref")
    rows = receipt.get("media_scenarios", [])
    if not isinstance(rows, list):
        issues.append("invalid_media_scenarios")
        rows = []

    seen = set()
    valid = {}
    for index, row in enumerate(rows):
        prefix = f"media_scenarios[{index}]."
        if not isinstance(row, dict):
            issues.append(prefix + "invalid_scenario")
            continue
        source, scenario = row.get("source"), row.get("scenario")
        if not isinstance(source, str) or source not in MEDIA:
            issues.append(prefix + "invalid_source")
            continue
        if not isinstance(scenario, str) or scenario not in MEDIA_SCENARIOS:
            issues.append(prefix + "invalid_scenario")
            continue
        if (source, scenario) in seen:
            issues.append(f"duplicate_scenario_{source}.{scenario}")
        seen.add((source, scenario))
        problems = ["missing_" + field for field in sorted(MEDIA_FIELDS - row.keys())]
        if row.keys() - MEDIA_FIELDS:
            problems.append("unexpected_field")
        if not MEDIA_FIELDS - row.keys():
            problems.extend(check_media_scenario(row, receipt, refs, simulated))
        if not problems:
            valid[index] = row
        issues.extend(prefix + problem for problem in problems)
    issues.extend(f"missing_scenario_{source}.{scenario}" for source in MEDIA for scenario in MEDIA_SCENARIOS
                  if (source, scenario) not in seen)
    claims = {token: name for name, token in named.items() if isinstance(token, str)}
    issues.extend(f"media_scenarios[{index}].reused_ref" for index in reused_media_refs(valid, claims))
    issues.extend(check_media_links(valid))
    return issues


HOLDOUT_MEASUREMENTS = ("quality", "latency", "cost", "isolation")


def holdout_measurement_ref(name, report):
    """同次摘錄共用來源、覆蓋及判決，項目名稱區分四個引用。"""
    payload = json.dumps([name, report], sort_keys=True, separators=(",", ":"), allow_nan=False)
    return "sha256:" + hashlib.sha256(payload.encode()).hexdigest()


def nonnegative_number(value):
    return type(value) in (float, int) and 0 <= value <= sys.float_info.max


def sufficient_grounded_citations(duplicates, ungrounded, slack):
    """slack（總引用數減去正確回答數）是否容得下重複與無依據引用。

    依 ragflow_holdout.citation_field_quality，重複計數恆不含首筆，故一旦
    duplicates>0 就還需額外至少 1 筆非重複引用佔用額度；該額外引用與無依據
    引用至多疊為同一筆（即 1<=ungrounded<=duplicates 時仍需 duplicates+2
    筆），其餘無依據引用各自另外佔用額度。
    """
    if duplicates == 0:
        minimum = ungrounded
    elif ungrounded == 0:
        minimum = duplicates + 1
    elif ungrounded > duplicates:
        minimum = ungrounded
    else:
        minimum = duplicates + 2
    return minimum <= slack


def valid_quality(mrr, citation, count, source, hits):
    total_citations = hits["answer_total_citations"]
    evaluated = mrr["evaluated_query_ids"]
    excluded = mrr["excluded_no_answer_query_ids"]
    if not isinstance(evaluated, list) or not isinstance(excluded, list):
        return False
    ids = evaluated + excluded
    if (not all(shared.present(q) for q in ids) or len(ids) != count
            or len(set(ids)) != count or not evaluated):
        return False
    total = mrr["numerator_sum"]
    n = citation["denominator"]
    correct = citation["numerator"]
    duplicates = citation["duplicate_citation_count"]
    ungrounded = citation["ungrounded_citation_count"]
    return (
        # 每筆查詢最多貢獻 1 分，且正分至少需要一次檢索命中。
        nonnegative_number(total) and total <= min(len(evaluated), hits["retrieval_total_hits"])
        and exact_snapshot(mrr, numerator_sum=total, denominator=len(evaluated),
                           value=total / len(evaluated), evaluated_query_ids=evaluated,
                           excluded_no_answer_query_ids=excluded, data_source=source)
        and type(n) is int and 0 < n <= len(evaluated)
        and type(correct) is int and 0 <= correct <= n
        # 每筆正確回答至少占一筆有依據且不重複的引用。其餘引用中，
        # 有重複的欄位還須保留首筆，且重複與無依據可重疊。
        and type(duplicates) is int and 0 <= duplicates
        and type(ungrounded) is int and 0 <= ungrounded
        and sufficient_grounded_citations(duplicates, ungrounded, total_citations - correct)
        and exact_snapshot(citation, numerator=correct, denominator=n, value=correct / n,
                           duplicate_citation_count=duplicates, ungrounded_citation_count=ungrounded,
                           data_source=source)
    )


def valid_rank_metrics(retrieval, source, retrieved):
    """截點指標與 mrr 同次計分，樣本相同，且不得超過命中數所能達到的值。"""
    mrr = retrieval["mrr"]
    groups = [retrieval[k] for k in ("recall_at_k", "precision_at_k", "ndcg_at_k")]
    recall = groups[0]
    if (not recall or any(not isinstance(group, dict) or group.keys() != recall.keys() for group in groups)
            or not all(re.fullmatch("[1-9][0-9]*", k) for k in recall)):
        return False
    slack = 1 + 1e-9  # 只容許多筆浮點相加的捨入誤差。
    n, previous = mrr["denominator"], 0
    for k in sorted(recall, key=int):
        totals = [group[k]["numerator_sum"] for group in groups]
        if not all(nonnegative_number(total) and total <= n * slack for total in totals) or not all(
            exact_snapshot(group[k], numerator_sum=total, denominator=n, value=total / n,
                           evaluated_query_ids=mrr["evaluated_query_ids"],
                           excluded_no_answer_query_ids=mrr["excluded_no_answer_query_ids"],
                           data_source=source) for group, total in zip(groups, totals)):
            return False
        # 三項同時為零或同時為正。截點內有命中的查詢，每筆至少貢獻 1/k 的 mrr。
        if (len({total > 0 for total in totals}) != 1 or totals[0] < previous
                or totals[1] * int(k) > retrieved * slack
                or max(totals) > mrr["numerator_sum"] * int(k) * slack):
            return False
        previous = totals[0]
    return True


def valid_abstention_conflict(answer, count, excluded, source):
    """每筆查詢恰屬引用、拒答或衝突其中一類，誤判分母為其餘類別之和。"""
    cited = answer["citation_correctness"]["denominator"]
    abstention = answer["abstention"]
    conflict = answer["conflict_detection"]
    n, correct, over = (abstention[k] for k in (
        "denominator", "numerator", "false_abstention_count"))
    m, detected, false = (conflict[k] for k in (
        "denominator", "numerator", "false_positive_count"))
    leaked = abstention["no_answer_queries_with_retrieval_hits"]
    return (
        all(type(v) is int for v in (n, correct, over, m, detected, false))
        and n == len(excluded) and n > 0 and m > 0 and cited + n + m == count
        and 0 <= correct <= n and 0 <= over <= cited + m
        and 0 <= detected <= m and 0 <= false <= cited + n
        and isinstance(leaked, list) and len(set(leaked)) == len(leaked)
        and set(leaked) <= set(excluded)
        and exact_snapshot(abstention, numerator=correct, denominator=n, value=correct / n,
                           false_abstention_count=over, false_abstention_denominator=cited + m,
                           false_abstention_rate=over / (cited + m),
                           no_answer_queries_with_retrieval_hits=leaked, data_source=source)
        and exact_snapshot(conflict, numerator=detected, denominator=m, value=detected / m,
                           false_positive_count=false, false_positive_denominator=cited + n,
                           false_positive_rate=false / (cited + n), data_source=source)
    )


def valid_latency(metric, count, source):
    low, median, p95, high = values = [metric[k] for k in ("min_ms", "p50_ms", "p95_ms", "max_ms")]
    if not (all(map(nonnegative_number, values)) and low <= median <= p95 <= high
            and exact_snapshot(metric, status="available", available=True, sample_count=count,
                               expected_count=count, min_ms=low, p50_ms=median, p95_ms=p95,
                               max_ms=high, data_source=source)):
        return False
    if count == 1:
        return low == high
    if count == 2:
        return (median == percentile_linear((low, high), 0.50)
                and p95 == percentile_linear((low, high), 0.95))

    # p95 落在最後兩筆之間時，倒數第二筆至少是中位數。從 21 筆起，
    # 最大值不再參與插值，僅憑摘要無法進一步縮小範圍。
    position = 0.95 * (count - 1)
    if position <= count - 2:
        return True
    weight = position - (count - 2)
    lower = percentile_linear((median, high), weight)
    if count == 3:
        return p95 == lower
    # 四筆時兩個中間值的平均為 median，較小者至少為 low。
    # 反推上界及再次插值可能累積數個浮點捨入誤差。
    upper = high
    if count == 4:
        penultimate = min(high, median + (median - low))
        upper = percentile_linear((penultimate, high), weight)
    return lower - 4 * math.ulp(lower) <= p95 <= upper + 4 * math.ulp(upper)


def valid_cost(metric, source):
    n = metric["query_count"]
    parts = {k: metric[k] for k in ("embedding_cost_usd", "rerank_cost_usd", "infra_cost_usd")}
    if type(n) is not int or n <= 0 or not all(map(nonnegative_number, parts.values())):
        return False
    # 與 evaluate_holdout 逐項相加的浮點順序一致，避免 Python 3.12 sum 的捨入差異。
    total = parts["embedding_cost_usd"] + parts["rerank_cost_usd"] + parts["infra_cost_usd"]
    return exact_snapshot(metric, status="available", available=True, currency="USD",
                          query_count=n, **parts, total_cost_usd=total,
                          cost_per_1k_queries_usd=total / n * 1000.0, missing_fields=[],
                          data_source=source)


def valid_index_lag(metric, source):
    n = metric["sample_count"]
    median, p95, high = values = [metric[k] for k in ("p50_ms", "p95_ms", "max_ms")]
    return (type(n) is int and n > 0 and all(map(nonnegative_number, values))
            and median <= p95 <= high
            and exact_snapshot(metric, status="available", available=True, sample_count=n,
                               p50_ms=median, p95_ms=p95, max_ms=high, data_source=source))


def valid_resources(metric, source):
    usage = {k: metric[k] for k in RESOURCE_REQUIRED_FIELDS}
    return (all(map(nonnegative_number, usage.values()))
            and exact_snapshot(metric, status="available", available=True, **usage,
                               missing_fields=[], data_source=source))


def valid_isolation(isolation, count, source):
    hits = isolation["cross_tenant_hits"]
    retrieved = hits["retrieval_total_hits"]
    cited = hits["answer_total_citations"]
    return (
        isolation.keys() == {"cross_tenant_hits", "scope_violations"}
        and all(type(v) is int and v > 0 for v in (retrieved, cited))
        and exact_snapshot(hits, retrieval_total_hits=retrieved, answer_total_citations=cited,
                           retrieval_cross_tenant_hits=0, answer_cross_tenant_citations=0,
                           retrieval_cross_tenant_query_ids=[], answer_cross_tenant_query_ids=[],
                           total_cross_tenant_hits=0, zero_leakage=True, total_queries=count,
                           data_source=source)
        and exact_snapshot(isolation["scope_violations"], withdrawn_hits=0,
                           internal_leak_hits=0, unapproved_hits=0)
    )


def valid_holdout_metrics(report, count, source):
    try:
        retrieval = report["retrieval_metrics"]
        answer = report["answer_metrics"]
        telemetry = report["telemetry_metrics"]
        isolation = report["isolation_metrics"]
        return (
            type(count) is int and count > 0 and isinstance(source, dict)
            and set(retrieval) == {"mrr", "recall_at_k", "precision_at_k", "ndcg_at_k"}
            and set(answer) == {"citation_correctness", "abstention", "conflict_detection"}
            and set(telemetry) == {"query_latency_ms", "cost_per_1k_queries",
                                   "index_update_lag_ms", "resources"}
            and valid_isolation(isolation, count, source)
            and valid_quality(retrieval["mrr"], answer["citation_correctness"], count, source,
                              isolation["cross_tenant_hits"])
            and valid_rank_metrics(retrieval, source, isolation["cross_tenant_hits"]["retrieval_total_hits"])
            and valid_abstention_conflict(
                answer, count, retrieval["mrr"]["excluded_no_answer_query_ids"], source)
            and valid_latency(telemetry["query_latency_ms"], count, source)
            and valid_cost(telemetry["cost_per_1k_queries"], source)
            and valid_index_lag(telemetry["index_update_lag_ms"], source)
            and valid_resources(telemetry["resources"], source)
        )
    except (KeyError, TypeError, OverflowError):
        return False


def check_holdout_distribution(coverage, count):
    """語言與文件格式各至少兩種，筆數合計等於完整查詢數。"""
    issues = []
    for field, allowed in (("language", LANGUAGES), ("document_type", DOCUMENT_TYPES)):
        if field not in coverage:
            issues.append("missing_holdout_" + field)
            continue
        counts = coverage[field]
        if (not isinstance(counts, dict) or counts.keys() - allowed
                or any(type(v) is not int or v < 1 for v in counts.values())):
            issues.append("invalid_holdout_" + field)
            continue
        if len(counts) < 2:
            issues.append("insufficient_holdout_" + field)
        if count is not None and sum(counts.values()) != count:
            issues.append(f"holdout_{field}_count_mismatch")
    return issues


def check_holdout_thresholds(report, comparable):
    """缺少的門檻列為待決。已提供的門檻以摘錄重算，指標本身無效時不比對。"""
    pending = ["pending_threshold_" + key for key in THRESHOLD_METRICS]
    if "thresholds" not in report:
        return ["missing_holdout_thresholds", *pending]
    thresholds = report["thresholds"]
    try:
        if not isinstance(thresholds, dict):
            raise ValueError("thresholds must be an object")
        validate_thresholds(thresholds)
    except (ValueError, OverflowError):
        return ["invalid_holdout_thresholds"]
    # 截點門檻須至少指定一個截點，空物件等同未決定。
    issues = [name for key, name in zip(THRESHOLD_METRICS, pending) if thresholds.get(key) in (None, {})]
    for name, _, actual, bound in threshold_checks(thresholds, report) if comparable else ():
        if actual is None:
            issues.append("unverified_threshold_" + name)
        elif actual < bound if name.startswith("min_") else actual > bound:
            issues.append("threshold_failed_" + name)
    return issues


def check_holdout(receipt, refs, simulated, baseline):
    report = receipt.get("holdout_report")
    if not isinstance(report, dict) or report.keys() | {"thresholds"} != {
        "holdout_ref", "image_digest_ref", "schema_version", "data_source", "coverage", "thresholds",
        "gate", "retrieval_metrics", "answer_metrics", "telemetry_metrics", "isolation_metrics",
    } or report["schema_version"] != HOLDOUT_SCHEMA_VERSION:
        return ["invalid_holdout_report"]

    issues = []
    if (report["holdout_ref"] != refs.get("holdout")
            or report["image_digest_ref"] != refs.get("image_digest")
            or report["holdout_ref"] == report["image_digest_ref"]):
        issues.append("holdout_ref_mismatch")

    source = report["data_source"]
    dataset = source.get("annotations_dataset_id") if isinstance(source, dict) else None
    if not shared.present(dataset) or not exact_snapshot(
        source, annotations_dataset_id=dataset, observations_run_id=receipt.get("run_id"),
        annotations_source_kind="synthetic" if simulated else "human_labeled",
        observations_source_kind="synthetic" if simulated else "recorded_ragflow",
        expected_engine_release=baseline.engine_release,
        expected_engine_image_digest=baseline.engine_image_digest,
        observed_engine_release=None if simulated else baseline.engine_release,
        observed_engine_image_digest=None if simulated else baseline.engine_image_digest,
    ):
        issues.append("invalid_holdout_source")

    coverage = report["coverage"] if isinstance(report["coverage"], dict) else {}
    count = coverage.get("complete_queries")
    if type(count) is not int or count <= 0:
        count = None
    if count is None or not exact_snapshot(
        {k: v for k, v in coverage.items() if k not in ("language", "document_type")},
        total_annotations=count, total_observations=count, matched_queries=count,
        complete_queries=count, missing_observation_query_ids=[],
        unexpected_observation_query_ids=[], incomplete_observation_query_ids=[],
    ):
        issues.append("invalid_holdout_coverage")
    issues.extend(check_holdout_distribution(coverage, count))
    if not exact_snapshot(
        report["gate"], passed=True, status="pass", failure_reasons=[],
        synthetic_only=simulated, engine_pin_matched=not simulated,
        live_acceptance_eligible=not simulated,
    ):
        issues.append("invalid_holdout_gate")
    comparable = valid_holdout_metrics(report, count, source)
    issues.extend(check_holdout_thresholds(report, comparable))
    if not comparable:
        issues.append("invalid_holdout_metrics")
    else:
        for name in HOLDOUT_MEASUREMENTS:
            expected = holdout_measurement_ref(name, report)
            if refs.get(name) != expected or expected in (report["holdout_ref"], report["image_digest_ref"]):
                issues.append(f"invalid_holdout_{name}_ref")
    return issues


# 各項演練須為正整數的觀察值與固定的必要結果，規則取自 docs/operations/ragflow.md 第 2 節與第 5 節。
RAGFLOW_DRILLS = {
    "update": (("previous_revision", "current_revision", "cited_revision"), {"superseded_hits": 0}),
    "withdrawal": ((), {"withdrawn_hits": 0}),
    "outage": ((), {"status": "UNKNOWN", "fallback_used": False}),
    "restore": (("expected_documents", "restored_documents"), {"cross_tenant_hits": 0}),
}
DRILL_FIELDS = {*CHANNEL_BINDING, "drill", "evidence_ref", "checked_count", "observed", "result"}
ADOPTION_REVIEW_FIELDS = {*CHANNEL_BINDING, "evidence_ref", "reviewer", "conclusion"}


def positive_count(value):
    return type(value) is int and value > 0


def check_ragflow_drill(row, receipt, refs):
    counts, fixed = RAGFLOW_DRILLS[row["drill"]]
    observed = row["observed"]
    issues = check_row_claim(row, receipt, refs.get(row["drill"]))
    if not positive_count(row["checked_count"]):
        issues.append("invalid_checked_count")
    if (not knowledge_projection(observed, counts, **fixed)
            or not all(positive_count(observed[k]) for k in counts)):
        issues.append("invalid_observed")
    elif row["drill"] == "update":
        if observed["current_revision"] <= observed["previous_revision"]:
            issues.append("revision_not_advanced")
        if observed["cited_revision"] != observed["current_revision"]:
            issues.append("cited_revision_mismatch")
    elif row["drill"] == "restore" and observed["restored_documents"] != observed["expected_documents"]:
        issues.append("document_count_mismatch")
    return issues


def check_adoption_review(receipt, refs):
    """採用由審查者決定，缺件或未核准一律列為待決。"""
    review = receipt.get("adoption_review")
    if not isinstance(review, dict):
        return ["pending_adoption_review"]
    issues = ["missing_" + field for field in sorted(ADOPTION_REVIEW_FIELDS - review.keys())]
    if review.keys() - ADOPTION_REVIEW_FIELDS:
        issues.append("unexpected_field")
    expected = {field: receipt.get(field) for field in CHANNEL_BINDING}
    expected["evidence_ref"] = refs.get("adoption_review")
    issues.extend(field + "_mismatch" for field, value in expected.items()
                  if field in review and review[field] != value)
    if "reviewer" in review and not knowledge_tokens(review, "reviewer"):
        issues.append("invalid_reviewer")
    if "conclusion" in review and review["conclusion"] != "accepted":
        issues.append("unaccepted_conclusion")
    return ["pending_adoption_review." + issue for issue in issues]


def check_ragflow(receipt, refs, simulated):
    names = (*RAGFLOW_DRILLS, "adoption_review")
    values = list(refs.values())
    issues = check_holdout(receipt, refs, simulated, candidate_baseline(receipt["candidate_sha"]))
    if not distinct_refs(refs, names) or any(values.count(refs[k]) > 1 for k in names if k in refs):
        issues.append("invalid_drill_ref")
    issues.extend(check_evidence_rows(receipt, "ragflow_drills", "drill", RAGFLOW_DRILLS, DRILL_FIELDS,
                                      lambda row: check_ragflow_drill(row, receipt, refs)))
    return issues + check_adoption_review(receipt, refs)


DESIGN_REVIEW_FIELDS = {*CHANNEL_BINDING, "review_ref", "journeys_ref", "receipt"}
DEVICE_OPERATIONS = {"mobile": "mobile_device", "keyboard": "physical_keyboard", "focus": "physical_keyboard",
                     "zoom": "zoom", "no_audio": "no_audio"}
DEVICE_FIELDS = {*CHANNEL_BINDING, "operation", "evidence_ref", "external_evidence", "device_environment",
                 "device_source", "result"}


def unknown_design_field(value, path=()):
    """依設計清單契約的欄位表檢查各層物件，不接受未定義的來源聲明。"""
    if isinstance(value, list):
        return any(unknown_design_field(item, (*path, "*")) for item in value)
    if not isinstance(value, dict):
        return False
    return (bool(value.keys() - design.KNOWN_CONTRACT_OBJECT_KEYS.get(path, frozenset()))
            or any(unknown_design_field(item, (*path, key)) for key, item in value.items()))


def check_design_items(receipt, baseline):
    """逐項指出缺漏、未覆蓋或未審查的需求與旅程，重複編號只看第一筆。"""
    issues = []
    requirements = receipt.get("requirements") if isinstance(receipt, dict) else None
    for section, expected in (("ui", baseline.ui_ids), ("journeys", baseline.journey_ids)):
        items = requirements.get(section) if isinstance(requirements, dict) else None
        records = {}
        for item in items if isinstance(items, list) else []:
            if isinstance(item, dict) and shared.present(item.get("id")):
                records.setdefault(item["id"].strip(), item)
        for name in expected:
            if name not in records:
                issues.append("missing_" + name)
                continue
            if records[name].get("status") != "covered":
                issues.append("uncovered_" + name)
            if records[name].get("review_status") != "reviewed":
                issues.append("unreviewed_" + name)
    return issues


def check_design_receipt(receipt, simulated):
    baseline = design.load_baseline()
    issues = check_design_items(receipt, baseline)
    if not isinstance(receipt, dict):
        return ["invalid_design_receipt", *issues]
    report = design.validate_receipt(receipt, baseline)
    for error in report["errors"]:
        code, name = error["code"], error.get("details", {}).get("requirement_id")
        if code == "MISSING_REQUIREMENT_ID" and name:
            continue  # 已由 check_design_items 逐項列出。
        if code == "DUPLICATE_REQUIREMENT_ID":
            issues.append("duplicate_" + name)
        elif (code == "UNKNOWN_REQUIREMENT_ID" and re.fullmatch("(?:UI|J)-[0-9]{1,3}", name)
              and name not in (*baseline.ui_ids, *baseline.journey_ids)):
            issues.append("unknown_" + name)
        else:
            issues.append(f"design_receipt.{error['location']}.{code}")
    if report["status"] != "VALID_COMPLETE":
        issues.append("incomplete_design_delivery")
    review = receipt.get("review")
    if not isinstance(review, dict) or review.get("status") != "reviewed":
        issues.append("unreviewed_design")
    else:
        if not knowledge_tokens({"reviewer": review.get("reviewer")}, "reviewer"):
            issues.append("invalid_design_reviewer")
        if review.get("conclusion") != "accepted":  # 設計清單檢查器允許自由文字，驗收只收明確核准。
            issues.append("unaccepted_design")
    if receipt.get("synthetic") is not simulated:
        issues.append("invalid_design_source")
    if unknown_design_field(receipt):
        issues.append("design_receipt.unexpected_field")
    return list(dict.fromkeys(issues))


def check_design_review(receipt, refs, simulated):
    review = receipt.get("design_review")
    if not isinstance(review, dict):
        issues = ["missing_design_review" if review is None else "invalid_design_review"]
        return issues + check_design_items(None, design.load_baseline())
    issues = ["design_review.missing_" + field for field in sorted(DESIGN_REVIEW_FIELDS - review.keys())]
    if review.keys() - DESIGN_REVIEW_FIELDS:
        issues.append("design_review.unexpected_field")
    expected = {field: receipt.get(field) for field in CHANNEL_BINDING}
    expected.update(review_ref=refs.get("design_review"), journeys_ref=refs.get("journeys"))
    issues.extend(f"design_review.{field}_mismatch" for field, value in expected.items()
                  if field in review and review[field] != value)
    return issues + check_design_receipt(review.get("receipt"), simulated)


def check_device_operation(row, receipt, refs, simulated):
    """核對單項操作的綁定、結果與裝置來源，實機規則同 V1-AT-047、060。"""
    operation = row["operation"]
    issues = check_row_claim(row, receipt, refs.get(operation))
    if row["external_evidence"] != DEVICE_OPERATIONS[operation]:
        issues.append("invalid_external_evidence")
    if row["device_environment"] not in (("simulation",) if simulated else shared.DEVICE_ENVIRONMENTS):
        issues.append("invalid_device_environment")
    if not (row["device_source"] == "fixture" if simulated
            else shared.is_physical_device_source(row["device_source"])):
        issues.append("invalid_device_source")
    return issues


def check_evidence_rows(receipt, field, name, expected, row_fields, check):
    """逐列核對具名證據，回報缺漏、重複與未知項。check 只收到欄位齊全的列。"""
    rows = receipt.get(field, [])
    if not isinstance(rows, list):
        return ["invalid_" + field, *(f"missing_{name}_{key}" for key in expected)]
    issues = []
    seen = set()
    for index, row in enumerate(rows):
        prefix = f"{field}[{index}]."
        key = row.get(name) if isinstance(row, dict) else None
        if not isinstance(key, str) or key not in expected:
            issues.append(prefix + "invalid_" + name)
            continue
        if key in seen:
            issues.append(f"duplicate_{name}_{key}")
        seen.add(key)
        problems = ["missing_" + column for column in sorted(row_fields - row.keys())]
        if row.keys() - row_fields:
            problems.append("unexpected_field")
        if not row_fields - row.keys():
            problems.extend(check(row))
        issues.extend(prefix + problem for problem in problems)
    return issues + [f"missing_{name}_{key}" for key in expected if key not in seen]


def check_row_claim(row, receipt, evidence_ref):
    """核對各列共用的綁定、引用與結果，只有 passed 算達成。"""
    issues = [field + "_mismatch" for field in CHANNEL_BINDING if row[field] != receipt.get(field)]
    if row["evidence_ref"] != evidence_ref:
        issues.append("evidence_ref_mismatch")
    if row["result"] not in shared.STATUSES:
        issues.append("invalid_result")
    elif row["result"] != "passed":
        issues.append("result_" + row["result"])
    return issues


def distinct_refs(refs, names):
    named = {name: refs[name] for name in names if name in refs}
    return knowledge_tokens(named, *named) and len(set(named.values())) == len(named)


def check_design_and_devices(receipt, refs, simulated):
    issues = [] if distinct_refs(refs, REQUIRED_REFS["design_and_devices"]) else ["invalid_design_ref"]
    issues.extend(check_design_review(receipt, refs, simulated))
    return issues + check_evidence_rows(
        receipt, "device_operations", "operation", DEVICE_OPERATIONS, DEVICE_FIELDS,
        lambda row: check_device_operation(row, receipt, refs, simulated))


COMPONENT_FIELDS = {*CHANNEL_BINDING, "component", "version", "evidence_ref", "result"}
# 其餘元件與證據都由候選產生，版本須為候選 SHA。
SCHEMA_COMPONENTS = {"migration", "db"}
PINNED_COMPONENTS = {"model", "provider", "runtime"}
FLOATING_VERSIONS = {"latest", "main", "master", "dev", "head", "stable", "nightly", "edge", "unknown"}


def valid_component_version(component, version, sha, baseline):
    if not isinstance(version, str):
        return False
    if component in SCHEMA_COMPONENTS:
        return version == baseline.migration
    if component == "media":
        return bool(re.fullmatch("[0-9a-f]{40}", version))
    if component == "ragflow":
        return version == baseline.engine_image_digest
    if component in PINNED_COMPONENTS:
        return (bool(re.fullmatch(r"(?=.*[0-9])[A-Za-z0-9][A-Za-z0-9._:@/-]{0,127}", version))
                and not FLOATING_VERSIONS & set(re.split("[._:@/-]", version.lower())))
    return version == sha


def check_component(row, receipt, refs, baseline):
    issues = check_row_claim(row, receipt, refs.get(row["component"]))
    if not valid_component_version(row["component"], row["version"], receipt["candidate_sha"], baseline):
        issues.append("invalid_version")
    return issues


def check_operational(receipt, refs):
    names = REQUIRED_REFS["operational_acceptance_sha"]
    issues = [] if distinct_refs(refs, names) else ["invalid_component_ref"]
    baseline = candidate_baseline(receipt["candidate_sha"])
    return issues + check_evidence_rows(receipt, "component_versions", "component", names, COMPONENT_FIELDS,
                                        lambda row: check_component(row, receipt, refs, baseline))


def component_version(receipt, component):
    return next(row["version"] for row in receipt["component_versions"] if row["component"] == component)


# 五類服務沿用 services/application/offers.py 的 KINDS，旅行社業務另列。
RELEASE_ITEMS = {
    **{f"F{n:02}": "features" for n in range(1, 13)},
    **dict.fromkeys(("agency", "lodging", "transport", "experience", "ticket", "travel_service"), "services"),
    **{f"UCV-11-{n:02}": "faults" for n in range(1, 13)},
    **dict.fromkeys(("single_case", "single_submission", "human_takeover", "tenant_isolation"), "negative_results"),
}
RELEASE_FIELDS = {*CHANNEL_BINDING, "item", "layer", "evidence_ref", "receipt_ref", "result",
                  "checked_count", "violation_count"}
RELEASE_LAYERS = ("not_run", "simulation", "database", "supplier_test", "production")


def check_release_item(row, receipt, refs):
    issues = check_row_claim(row, receipt, refs.get(RELEASE_ITEMS[row["item"]]))
    if row["layer"] not in RELEASE_LAYERS:
        issues.append("invalid_layer")
    elif row["layer"] != receipt.get("environment"):
        issues.append("insufficient_layer_" + row["layer"])
    if not knowledge_tokens(row, "receipt_ref"):
        issues.append("invalid_receipt_ref")
    if type(row["checked_count"]) is not int or row["checked_count"] < 1:
        issues.append("invalid_checked_count")
    if type(row["violation_count"]) is not int or row["violation_count"] != 0:
        issues.append("invalid_violation_count")
    return issues


def check_release_items(receipt, refs):
    issues = [] if distinct_refs(refs, dict.fromkeys(RELEASE_ITEMS.values())) else ["invalid_release_ref"]
    issues.extend(check_evidence_rows(receipt, "release_items", "item", RELEASE_ITEMS, RELEASE_FIELDS,
                                      lambda row: check_release_item(row, receipt, refs)))
    rows = receipt.get("release_items")
    seen = {value for value in refs.values() if isinstance(value, str)}
    for index, row in enumerate(rows if isinstance(rows, list) else []):
        token = row.get("receipt_ref") if isinstance(row, dict) else None
        if isinstance(token, str):
            if token in seen:
                issues.append(f"release_items[{index}].reused_ref")
            seen.add(token)
    return issues


# 各步驟後的開關狀態、須為正整數的觀察值與固定的必要結果，規則取自 services/ops/canary.py 與
# unified-conversation.md 第 4 節、第 8 節。
ROLLOUT_STEPS = {
    "approval": ("DISABLED", (), {}),
    "owner": ("ENABLED", (), {"single_owner": True}),
    "monitoring": ("ENABLED", (), {"stop_alerts": 0, "export_failures": 0}),
    "stop_writes": ("STOPPED", ("rejected_operations",), {"dispatched_operations": 0}),
    "reconciliation": ("STOPPED", (), {"pending": 0, "unknown": 0, "in_flight": 0}),
    "restore": ("STOPPED", (), {"replay_verified": True, "added_writes": 0}),
    "rollback": ("DISABLED", (), {"schema_compatible": True, "external_committed": False}),
    "reenable": ("ENABLED", (), {"single_owner": True}),
}
ROLLOUT_CHANNELS = ("LINE", "WEB", "EMAIL", "VOICE")
ROLLOUT_FIELDS = {*CHANNEL_BINDING, "channel", "step", "mode", "policy_version", "occurred_at", "approval_ref",
                  "evidence_ref", "observed", "result"}
# 後者沿用前者的開關設定，其版本須相同。未列為後者的步驟各自變更設定，須用新的版本。
SAME_POLICY = (("owner", "monitoring"), ("stop_writes", "reconciliation"), ("stop_writes", "restore"))


def check_rollout_step(row, receipt, refs):
    mode, counts, fixed = ROLLOUT_STEPS[row["step"]]
    observed = row["observed"]
    issues = check_row_claim(row, receipt, refs.get(row["step"]))
    if row["channel"] not in ROLLOUT_CHANNELS:
        issues.append("invalid_channel")
    if row["mode"] != mode:
        issues.append("invalid_mode")
    if row["approval_ref"] != refs.get("approval"):
        issues.append("approval_ref_mismatch")
    if not shared.present(row["policy_version"]) or row["policy_version"] != row["policy_version"].strip():
        issues.append("invalid_policy_version")
    if channel_time(row["occurred_at"]) is None:
        issues.append("invalid_occurred_at")
    if (not knowledge_projection(observed, counts, **fixed)
            or not all(positive_count(observed[k]) for k in counts)):
        issues.append("invalid_observed")
    return issues


VOICE_GATE_PATH = "services/voice/gateway_store.py"


def voice_gate_in(sha):
    """候選的 GatewayStore.turn 與 execution 是否都呼叫 canary_open。只做靜態解析，不證明停寫有效。"""
    try:
        tree = ast.parse(git_query("cat-file", "blob", f"{sha}:{VOICE_GATE_PATH}"))
    except (ValueError, SyntaxError, RecursionError, MemoryError):  # 後兩者為巢狀過深而無法解析。
        return False
    gates = {alias.asname or alias.name for node in tree.body
             if isinstance(node, ast.ImportFrom) and node.module == "services.ops.canary"
             for alias in node.names if alias.name == "canary_open"}
    methods = {item.name: item for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "GatewayStore"
               for item in node.body if isinstance(item, ast.FunctionDef)}

    def called(name):
        calls = [node.func for node in ast.walk(methods[name]) if isinstance(node, ast.Call)] if name in methods else []
        return ({func.id for func in calls if isinstance(func, ast.Name)},
                {func.attr for func in calls if isinstance(func, ast.Attribute)
                 and isinstance(func.value, ast.Name) and func.value.id == "self"})

    helper = bool(gates & called("_canary_open")[0])
    return all(gates & names or helper and "_canary_open" in attributes
               for names, attributes in map(called, ("turn", "execution")))


def check_rollout(receipt, refs):
    issues = [] if distinct_refs(refs, REQUIRED_REFS["canary_recovery"]) else ["invalid_canary_ref"]
    rows = receipt.get("rollout_steps")
    if (any(isinstance(row, dict) and row.get("channel") == "VOICE" for row in (rows if isinstance(rows, list) else []))
            and not voice_gate_in(receipt["candidate_sha"])):
        issues.append("voice_gate_not_in_candidate")
    problems = check_evidence_rows(receipt, "rollout_steps", "step", ROLLOUT_STEPS, ROLLOUT_FIELDS,
                                   lambda row: check_rollout_step(row, receipt, refs))
    if problems:
        return issues + problems  # 步驟齊全且各自有效時，才核對先後與版本。
    steps = {row["step"]: row for row in receipt["rollout_steps"]}
    if len({row["channel"] for row in steps.values()}) != 1:
        issues.append("mixed_rollout_channels")
    times = {step: channel_time(row["occurred_at"]) for step, row in steps.items()}
    order = list(ROLLOUT_STEPS)
    issues.extend(f"{step}.reversed_time" for previous, step in zip(order, order[1:]) if times[step] < times[previous])
    versions = {step: row["policy_version"] for step, row in steps.items()}
    issues.extend(f"{step}.policy_version_mismatch" for base, step in SAME_POLICY if versions[step] != versions[base])
    inherited = {step for _, step in SAME_POLICY}
    issues.extend(f"{step}.reused_policy_version" for index, step in enumerate(order)
                  if step not in inherited and versions[step] in {versions[earlier] for earlier in order[:index]})
    return issues


def check_travel(row, data, environment, tenant):
    key = row["id"]
    issues = []
    allowed = RECEIPT_FIELDS.copy()
    row_fields = ROW_FIELDS
    if key.startswith("UCV-"):
        allowed.update((*LINKS, "events"))
    elif key == "native_voice_media":
        allowed.update(("phone_source", "webrtc_source", "media_scenarios"))
    elif key == "real_channels":
        allowed.add("channel_operations")
    elif key == "ragflow_measurements":
        allowed.update(("holdout_report", "ragflow_drills", "adoption_review"))
    elif key == "design_and_devices":
        allowed.update(("design_review", "device_operations"))
    elif key == "operational_acceptance_sha":
        allowed.add("component_versions")
    elif key == "release_matrix":
        allowed.add("release_items")
    elif key == "canary_recovery":
        row_fields = ROW_FIELDS | {"deployment_inventory"}
        allowed.update(("retirement_decision", "assessment_id", "snapshots", "rollout_steps"))
        issues.extend(check_retirement(row, data))
    if row.keys() - row_fields or data.keys() - allowed:
        issues.append("unexpected_field")
    for field in ("id", "case", "entry", "run_id", "environment", "data_source", "tenant_id"):
        if not shared.present(row.get(field)) or row[field] != data.get(field):
            issues.append(f"{field}_mismatch")
    if any(item.get("project") != "travel-ai-platform" for item in (row, data)):
        issues.append("invalid_project")
    if data.get("tenant_id") != tenant:
        issues.append("tenant_scope_mismatch")
    if (not isinstance(environment, str) or environment not in SOURCES
            or data.get("environment") != environment):
        issues.append("invalid_environment")
    elif data.get("data_source") != SOURCES[environment]:
        issues.append("invalid_data_source")
    simulated = environment == "simulation"
    refs = data.get("refs")
    if not isinstance(refs, dict):
        refs = {}
    required = REQUIRED_REFS.get(key, UCV_REFS)
    if key == "UCV-AT-004":
        required = (*UCV_REFS, *IDENTITY_REFS.values())
    if key == "UCV-AT-012":
        required = (*UCV_REFS, *ISOLATION_REFS.values())
    if key in ("UCV-AT-001", "UCV-AT-004", "UCV-AT-012"):
        for value in (data.get(k) for k in LINKS):
            if (not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", value)
                    or re.fullmatch(r"[0-9_-]+", value)):
                issues.append("invalid_identity_ref")
                break
    if refs.keys() - set(required):
        issues.append("unexpected_ref")
    for field in required:
        if not shared.present(refs.get(field)):
            issues.append(f"missing_ref_{field}")
    if key == "real_channels":
        issues.extend(check_channels(data, refs))
    if key == "ragflow_measurements":
        issues.extend(check_ragflow(data, refs, simulated))
    if key == "native_voice_media":
        issues.extend(check_native_media(data, refs, simulated))
    if key == "design_and_devices":
        issues.extend(check_design_and_devices(data, refs, simulated))
    if key == "operational_acceptance_sha":
        issues.extend(check_operational(data, refs))
    if key == "release_matrix":
        issues.extend(check_release_items(data, refs))
    if key == "canary_recovery":
        issues.extend(check_rollout(data, refs))
    if key.startswith("UCV-"):
        issues.extend(check_events(key, data, simulated))
    return issues


def read_release_rows(directory, ref, name):
    if not shared.present(ref):
        return [], [f"missing_ref_{name}"]
    try:
        path = (directory / ref).resolve()
        if Path(ref).is_absolute() or path.parent != directory:
            return [], [f"invalid_{name}_matrix_path"]
        if not path.is_file():
            return [], [f"missing_{name}_matrix"]
        rows = shared.parse_evidence_json(path.read_bytes())
    except (ValueError, OSError, RuntimeError):
        return [], [f"unreadable_{name}_matrix"]
    if not isinstance(rows, list):
        return [], [f"invalid_{name}_matrix"]
    prefix = name.upper() + "-AT-"
    issues = [f"invalid_{name}_row_{i}" for i, row in enumerate(rows, 1)
              if not isinstance(row, dict) or not shared.present(row.get("id"))
              or not row["id"].startswith(prefix)]
    return rows, issues


def check_release_matrix(refs, directory, sha, matrix, travel, main_rows, scope):
    rows = []
    issues = []
    for name in ("v1", "ucv"):
        claims, errors = read_release_rows(directory, refs.get(name), name)
        rows.extend(claims)
        issues.extend(errors)
    if issues:
        return issues

    # UCV 只計發布列，稍後比對主清單摘要。七項主驗收保留所有申報，
    # 接在發布列之後，避免改變 unknown_matrix_row 的列號。
    rows.extend(row for row in main_rows if isinstance(row, dict)
                and shared.present(row.get("id")) and row["id"] in REQUIRED_REFS)
    report = shared.audit(rows, sha, directory, matrix)
    issues.extend(f"unknown_matrix_row_{error['row']}" for error in report["errors"])
    claims = {row["id"]: row for row in rows}
    journey = {result["id"]: result for result in travel["rows"]}
    for result in report["rows"]:
        key = result["id"]
        if result["issues"]:
            # 同一旅程收據在兩次稽核都失敗時，沿用主清單的逐列缺件。
            original_issues = journey.get(key, {}).get("issues", [])
            repeated = set(original_issues)
            if repeated.intersection(result["issues"]) & {"failed", "skipped"}:
                repeated.add("status_mismatch")
            issues.extend(f"{key}.{issue}" for issue in result["issues"] if issue not in repeated)
            continue
        if key in REQUIRED_REFS:
            continue  # 主驗收的收據與領域規則已由 verify 核對。
        row = claims[key]
        source = result["evidence"]
        if key.startswith("UCV-AT-"):
            original = journey[key]
            if (result["manifest_row_sha256"] != original.get("manifest_row_sha256")
                    or source != original.get("evidence")
                    or row.keys() - ROW_FIELDS
                    or any(row.get(field) != scope.get(field) for field in ("project", "tenant_id"))):
                issues.append(f"{key}.journey_mismatch")
            continue

        if key not in shared.DEVICE_EVIDENCE:
            environment = row["environment"]
            if environment not in SOURCES or row["data_source"] != SOURCES[environment]:
                issues.append(f"{key}.invalid_data_source")
            elif scope.get("environment") != "simulation" and environment != scope.get("environment"):
                issues.append(f"{key}.environment_mismatch")
        records = [row]
        if "checkout_count" not in source:
            receipt, _, _ = shared.read_receipt(directory / source["receipt"], sha)
            if receipt["raw_sha256"] != source["raw_sha256"]:
                issues.append(f"{key}.receipt_changed")
            records.append(receipt)
            if receipt.keys() - (BINDING | {"log", "raw_sha256", "account_scope", "operations",
                                            "external_evidence", "original_log_sha256"}):
                issues.append(f"{key}.unexpected_field")
        if row.keys() - ROW_FIELDS:
            issues.append(f"{key}.unexpected_field")
        for field in ("project", "tenant_id", "case", "id"):
            expected = scope.get(field) if field in ("project", "tenant_id") else row[field]
            if any(field in record and record[field] != expected for record in records):
                issues.append(f"{key}.{field}_mismatch")
    return issues


def verify(sha, manifest):
    full_matrix = shared.read_matrix(require_index=True)
    matrix = {key: spec for key, spec in full_matrix.items()
              if key.startswith("UCV-AT-")}
    matrix.update({key: {"expected": key} for key in REQUIRED_REFS})
    rows = shared.parse_evidence_json(manifest.read_bytes())
    directory = manifest.parent.resolve()
    common = shared.audit(rows, sha, directory, matrix)
    candidate_baseline(sha)  # 即使沒有收據用到版本，讀不到候選提交也先停止。
    tool = tool_state()
    by_id = {row["id"]: row for row in rows if isinstance(row, dict)
             and shared.present(row.get("id"))}
    scope = by_id.get("operational_acceptance_sha", {})
    environment = scope.get("environment")
    gaps = {}
    checked = []
    decision = None
    release_refs = None
    media_version = gateway_sha = None
    for result in common["rows"]:
        key = result["id"]
        issues = result["issues"]
        if not issues:
            source = result["evidence"]
            if "checkout_count" in source:
                issues.append("travel_json_receipt_required")
            else:
                data, _, _ = shared.read_receipt(directory / source["receipt"], sha)
                if data["raw_sha256"] != source["raw_sha256"]:
                    issues.append("receipt_changed")
                else:
                    issues.extend(check_travel(by_id[key], data, environment, scope.get("tenant_id")))
                    if key == "operational_acceptance_sha" and not issues:
                        media_version = component_version(data, "media")
                    if key == "native_voice_media" and not issues:
                        gateway_sha = data["refs"]["gateway_sha"]
                    if key == "release_matrix" and not issues:
                        release_refs = data["refs"]
                    if key == "canary_recovery" and not issues:
                        decision = data["retirement_decision"]
        if issues:
            gaps[key] = issues
        else:
            checked.append(key)
    if media_version and gateway_sha and media_version != gateway_sha:
        gaps["operational_acceptance_sha"] = ["media_gateway_mismatch"]
        checked.remove("operational_acceptance_sha")
    # 先核對所有主清單收據的原始摘要，再啟動第二次跨矩陣稽核。
    if release_refs is not None:
        issues = check_release_matrix(release_refs, directory, sha, full_matrix | matrix, common, rows, scope)
        if issues:
            gaps["release_matrix"] = issues
            checked.remove("release_matrix")
    return {"candidate_sha": sha, **tool, "retirement_decision": decision,
            "structure_complete": not gaps and not common["errors"],
            "mode": {"simulation": "simulation", "supplier_test": "supplier_test_claim",
                     "production": "production_claim"}.get(environment, "unknown")
            if isinstance(environment, str) else "unknown",
            "external_acceptance": "external_pending", "gaps": gaps, "structurally_valid": checked,
            "invalid_rows": [item["row"] for item in common["errors"]]}


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("sha")
    parser.add_argument("manifest", type=Path)
    args = parser.parse_args()
    try:
        report = verify(args.sha, args.manifest)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
        parser.error(str(exc))
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["structure_complete"] and report["mode"] != "simulation" else 1


if __name__ == "__main__":
    raise SystemExit(main())
