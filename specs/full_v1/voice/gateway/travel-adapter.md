# FV1-VOICE-GATEWAY 開發交付紀錄

本卡以 UCV-08（Travel 20d55580c830a55f6616b92825ba7850fe0ca8d8）為基線，接續 FV1-VOICE、ENG-10、DRTS-VOICE-REUSE-01、AOH-03、AOH-06。對照 F04、F05、V1-AT-015～019、035、058～059、UCV-AT-001～003、005～009。原始 DRTS 參照為 5dc60feff7d3b0c087433b3a985906cf35c091de，沿用 [契約與能力盤點](upstream-gaps.json) 的獨立 Gateway 邊界，未抽取 DRTS 程式或引入新套件。

## 使用方式與權威來源

由可信 ingress 在原案呼叫 VoiceService.create_thread_bound_session 和 start_session，經既有驗身流程核發 session_grant。每個 Gateway 註冊一個 TravelGateway，注入租戶白名單、resolve 與 GatewayStore。resolve 只從當前已驗證渠道連線取得 VoiceRoute，拒絕由來電號碼、語音或模型參數選擇身分。GatewayStore.transaction 開啟該據點與登入者的短 store_transaction。segment 依可信來源事件讀取已核實的 Segment，agent_options 提供當前 View、read_tool、holder 及既有 worker 或售後 runtime。resume_reader 只從本地授權來源重讀交還證據。canary 讀取目前的渠道登錄表，須與 ThreadRuntime 使用同一來源，未設定時只有 MOCK 不設限。這些都是伺服端接線點，不能從 webhook 反序列化。

| 驗收項 | 實作與觸發情境 | 可重跑證據及限制 |
| --- | --- | --- |
| voice_binding | services/voice/gateway.py 的 connect、ingest、reconnect 逐次比對已准入 route。gateway_store.py 的 _lock 核對 Thread、channel_session、voice_session、session_grant 與最新 identity_link。會話代次、Gateway owner epoch 和 Thread lease 分開。非同步附件仍走 receive_asynchronous_media。 | test_travel_gateway.py 的 foreign_event、identity_switch 和 reconnect。正式 PG 的兩種電話綁定與降版見末節 0016 回歸。 |
| barge_in | Gateway 停止舊回覆，record 中斷未播完的播放，_turn 拒絕被插話取代的回合。correct 才提高需求版本。訂位須再經 booking_confirmation、verify_consent 與可信決策快照，含日期時區、總價幣別與完整退改條件。人工未接沿用 transfer_followup。接通須保存真實橋接證據，交還須核對相同 transfer、已驗證 PBX CLAIM、登入者 RETURN 及五類 RESUME 讀取。 | test_travel_gateway_pg.py 覆蓋等候、改口、未接、接通、交還及重連。Thread 服務負責驗證並寫入 REQUEST、CLAIM，attempt 使用本地 transfer UUID。暫停授權時拒絕接手。 |
| media_rights | 告知和錄音決定分開。拒錄仍可通話。語音回合的逐字稿參照需同時符合 Gateway 與 Travel 政策。VoiceGateway.Media outbox 只留識別、語言、可信度、時序與收據關聯，不存原文或音檔。播放時由 access 重讀當前角色、用途、案件、保留期限與錄音狀態。付款僅由既有安全連結流程處理。 | test_separate_media_rights、test_denied_recording_live_turn_and_barge_in。未連真實音檔庫。 |
| gateway_tests | gateway_tools 投影共用目錄，所有業務工具進入 run_turn。Thread.ToolResult 與 TOOL_RECEIPT 由原執行層寫入。語音回傳同一 receipt_id、結果與 call_id。UNKNOWN 保持未知。斷線後文字端只用 receipt.lookup。 | test_receipt_survives_barge_in_and_reconnect 模擬 PG snapshot。test_voice_submission_then_line_lookup_reads_same_receipt 使用正式 repository、合成售後來源、WebRTC 契約握手，檢查 LINE 的 receipt 與一次 submit。 |

## 驗證與缺件

開發環境 Linux、Python 3.12、db/requirements.txt。執行 python3 scripts/validate_repository.py、python3 -m pytest tests --ignore=tests/db -q、python3 -m pytest tests/full_v1/voice -q、git diff --check。Hosted Ubuntu 24.04 依 repository-validation.yml 執行 PostgreSQL 16 migration lifecycle 及 pytest tests/db -v。版本、退出碼及實測計數隨同一 SHA 的分支檢查及機器交接紀錄核對。先前 anchor 的檢查不代替後續版本。

- 0006_voice_multimedia_handoff.up.sql 的 voice_session.transport 限 WEBRTC、SIP_TEST。GatewayStore 嚴格比對原生 transport，拒絕將 SIP_TRUNK 或 PBX_ARI_EXTERNAL_MEDIA 冒充其中任一值。0016 僅擴充傳輸值，正式電話准入仍需完成供應商驗收。預設 connector 拒絕未配置 WebRTC 和 SIP；測試注入 MOCK 能力，只驗契約。
- VOICE-E2E-TRAVEL-01 需取得書面重用授權、測試租戶與角色、商家同意和保留政策、實名測試號碼與 carrier trunk、PJSIP 及 ARI/ExternalMedia 端點、真人佇列、WebRTC 信令與 ICE/TURN、原生雙工 provider 帳號及可追溯媒體證據。分環境核實編解碼、時序、重撥、拒錄、播放與實際轉接。SIP_TEST、loopback 和合成接聽不能列為真實驗收。
- 未部署，未操作真實交易。沿用既有版本與授權邊界，未新增執行成本。真實通話、媒體與儲存費率待供應商核實。退出時停用新准入並保留原 Thread、收據與查核，恢復時重驗授權及原操作，禁止重送。Gateway 的連線狀態仍由原邊界在程序內管理，程序重啟後需重新驗身，不得由歷史紀錄推定仍在通話。

### Gateway 已消耗事件但 PG 寫入失敗

在 4cae3aa4d1b51f87a688b34f0e0e13fa646793f7 加入 test_retry_projection_without_dispatching_again，模擬首次 record 連線失敗。重送只得到 diagnostic，未補寫，pytest -k retry_projection 退出 1。修正後同一程序依 session 暫存無原始音訊或逐字稿的 envelope 與結果，要求依序投遞。重送須符合完整識別與內容雜湊，重查身分與保留權限，只重試冪等 record。異動 item 或內容會被拒絕。測試檔 test_travel_gateway.py 共 9 項通過，退出 0。程序中斷仍須依原執行收據查核，不可重送。此處只模擬資料庫連線失敗。

### 媒體補寫前改口或切換控制權（barge_in、voice_binding）

在 e8b330f9e28f8b6dc8a6ecfd02095de8a4ff9726 套入新案例，Linux Python 3.12.3 執行 /tmp/fvenv/bin/python -m pytest tests/full_v1/voice/test_travel_gateway.py -q -k pending_turn，1 failed，退出 1。首次逐字稿寫入失敗後，correct 仍能先改變需求版本。GatewayStore.record 會在補寫時讀取當下版本，舊回合可能因此歸到新需求。若此時先接通或交還，舊事件也會被 ingest 的 owner_epoch 檢查拒絕。

TravelGateway._require_projected 將原有重連限制套用至 correct、transfer_result 和 release。呼叫端須依 session 序列處理，先補寫完全相符的事件，再重試控制操作。錄音撤回仍可進行。上述測試使用實際 Gateway 和 adapter，模擬儲存失敗與控制操作，確認改口及接通被拒、補寫後可改口。修正後同一檔案 10 passed，退出 0。未模擬多程序並行或真實電話。

### 原生電話建立與重播（voice_binding，部分驗證）

e3f05b7ca990c49acb59e423ba16b030b11a08f5 加入 tests/full_v1/voice/test_native_binding.py，Linux Python 3.12.3 執行 /tmp/fvenv/bin/python -m pytest tests/full_v1/voice/test_native_binding.py -q，兩項皆在 VoiceService._validate_transport 拋出 ValueError，退出 1。修正後 bind_voice_session 只在可信 Thread 入口接受 SIP_TRUNK 和 PBX_ARI_EXTERNAL_MEDIA。一般 create_session 仍限 WEBRTC、SIP_TEST。兩者共用 _create_session 的案件和媒體政策檢查。重播先比對原綁定與傳輸類型。

合成 repository 回應驗證原值傳入、同一 session 重播、拒絕跨傳輸類型與未綁定電話。/tmp/fvenv/bin/python -m pytest tests/full_v1/voice -q --disable-warnings 共 164 passed，退出 0。tests/db/full_v1_voice/test_thread_binding.py 另檢查 WEBRTC 重播不能改成任一電話類型。此項可以在 0015 執行。首次電話 INSERT 仍會被 0006 的 CHECK 拒絕，交易回滾。待共用檔 owner 擴充限制、核對含電話資料時拒絕降版，並在正式 PG 測兩種電話建立及重播後才可開通。

### 0015 正式資料庫首次電話寫入失敗（voice_binding，0016 修復前）

0fd8ccae89221011189d27a24079cd1ee220b333 只以合成 repository 驗證電話正向流程。03df5d79008b8ab44723f43e2b329a17ecabba52 新增 tests/db/full_v1_voice/test_thread_binding.py 的 test_native_phone_persists_and_replays_without_transport_substitution。[Hosted PG16 job](https://github.com/ajoe734/travel-ai-platform/actions/runs/50790720161/job/156739993202) 在 Ubuntu 24.04 以 pytest tests/db -v 跑正式 migration、合成租戶及 VoiceService.create_thread_bound_session → bind_voice_session → voice_repository.create_session。SIP_TRUNK 與 PBX_ARI_EXTERNAL_MEDIA 均在首次 INSERT 觸發 voice_session_transport_check。兩例都先確認 savepoint 回滾後 VoiceSession、ChannelSession、Thread 為零，Case 和 Order 數量不變，再重拋原始 CheckViolation。跨交易重播及禁止替換 transport 的後續斷言尚未執行。

該次 DB 1150 passed、2 failed、1 xfailed（test_history_receipt_gap）、0 skipped，退出 1。現有 15 版 migration lifecycle 與非 DB 3945 passed，退出 0。Linux Python 3.12.3 本機 /tmp/fvenv/bin/python -m pytest tests/full_v1/voice -q --disable-warnings 共 164 passed，python3 scripts/validate_repository.py 與 git diff HEAD^ HEAD --check 均退出 0。

待 Supervisor 指派共用檔單一寫入者。下一版 migration 須保留既有資料並允許兩個原生值，含電話資料時降版須拒絕且維持資料及版本。同步 repository-validation.yml 升級與重建版數，重跑上述兩例及含資料降版驗證。未執行真實電信、媒體或部署。

### 含資料升降版回歸（voice_binding）

基線 f933e21324e7c9aef37adca0237498ea6195a94d 的 [PG16 回歸](https://github.com/ajoe734/travel-ai-platform/actions/runs/50791512121) 仍有兩種電話首次寫入失敗。tests/db/full_v1_voice/test_thread_binding.py 新增 test_populated_voice_upgrade_and_refused_downgrade，依目前預計的 0016 版設計。每種原生通話各自使用獨立空庫，先在 0015 透過 app_role 建立 WEBRTC 與 SIP_TEST，再比較升級前後完整 VoiceSession、ChannelSession 及 Thread。寫入原生通話後以 db.migrate.downgrade 嘗試退回 0015，要求拒絕、版本及資料均保留，且可用原識別重播。若 Supervisor 改派其他版號，需同步調整升降版目標。尚缺共用 migration，不能將測試收集成功視為 PG 驗收。

### 舊通話降版與再升級（voice_binding，待共用 migration）

1564dba37bba53ff47f247a8f8ba3a919739fcc9 的 [PG16 job](https://github.com/ajoe734/travel-ai-platform/actions/runs/50795733591/job/156757044767) 執行 pytest tests/db -v，1150 passed、4 failed、1 xfailed、0 skipped，退出 1。兩種電話首次寫入及含資料升降版都在 INSERT 遭 voice_session_transport_check 拒絕。db.migrate.upgrade 以目標版號為上限，找不到 0016 也會回傳空清單。test_populated_voice_upgrade_and_refused_downgrade 現先核對實際套用版本，讓缺版與新限制不符能分別定位。

正式 PG 回歸需先證明只有 WEBRTC 與 SIP_TEST 時可降回 0015、保留三表與版本、原生寫入重新遭舊限制拒絕。再升級後才測原生寫入、拒絕降版與重播。此正向降版能排除一律拒絕降版的實作。共用檔未到位前，兩種電話的後續斷言仍待驗。

### 同意狀態提交結果未知（media_rights）

在 cdfea3a27c241f8be574b85c404f4a8b1d8abc0d 加入 test_recording_commit_failure_disables_retention_but_keeps_call，執行 /tmp/fvenv/bin/python -m pytest tests/full_v1/voice/test_travel_gateway.py -q -k recording_commit_failure，2 failed，退出 1。測試用合成資料，模擬 store.control 離開時提交失聯，實際呼叫 TravelGateway 與 VoiceGatewayBoundary。GRANTED 後仍在錄音，DECLINED 且另允許逐字稿時仍能保存逐字稿。

8400c803472bf5bad9aa78e3652b132952510b85 的 TravelGateway.recording 在 Gateway 已套用權限但交易離開時拋錯的情況，以 POLICY_DISABLED 關閉錄音及逐字稿保存，清除 manifest 參照，維持即時通話並傳回原錯誤。這是執行層停止保存，不能解讀為旅客主動撤回。提交是否成功仍須查核，不能據此推定 PG 已回滾或重新開啟錄音。同檔 pytest -q --disable-warnings 共 12 passed，退出 0。

合併 dev 5f07dc518ec3510252db32407f8b8ded32498b96 後，7329075f9bbc09db69607ea31bb98d1123dcde52 在 Linux Python 3.12.3 執行 /tmp/fvenv/bin/python -m pytest tests/full_v1/voice tests/full_v1/conversations -q --disable-warnings，655 passed、0 failed、0 skipped。python3 scripts/validate_repository.py 和 git diff origin/dev...HEAD --check 均退出 0。未測真實提交失聯、電信媒體或部署。

### 0016 納入前的重現（voice_binding）

cdfea3a27c241f8be574b85c404f4a8b1d8abc0d 的 [PG16 job](https://github.com/ajoe734/travel-ai-platform/actions/runs/50798130756/job/156765094441) 執行 pytest tests/db -v，1188 passed、4 failed、1 xfailed、0 skipped，退出 1。兩種原生電話首次 INSERT 遭 0006 限制拒絕。另兩例在 migrate.upgrade 回傳空清單時停止。dev 5f07dc518ec3510252db32407f8b8ded32498b96 仍缺 0016，待 Supervisor 協調 migration 與工作流版數的單一寫入者。原生電話重播、禁止替換、舊資料降版和含電話拒絕降版仍待正式 PG 驗證。

### 撤回時資料庫無法連線（media_rights）

基線 a2aa0e87639d916fcc082fd917132e8a1a4a79b9 執行 `/tmp/fvenv/bin/python -m pytest tests/full_v1/voice/test_travel_gateway.py -q -k revocation_stops_capture`，2 failed、12 deselected，退出 1。合成通話先經 TravelGateway.notice 和 recording，分別啟用錄音加逐字稿、只啟用逐字稿。撤回時模擬 store.control 取得連線失敗，此時尚未取得本次套用結果，舊有保存權限仍生效。

9e1da227e9d80d44733baf08f75eee858bbf5b50 的 TravelGateway.recording 在已驗證路由的 REVOKED 請求失敗時讀回 Gateway 狀態。若先前仍錄音或保存逐字稿，以 POLICY_DISABLED 停止保存並清除 manifest 參照，保留即時通話及原始錯誤。資料庫撤回紀錄仍須另行查核。同檔 `-q --disable-warnings` 共 14 passed、0 failed、0 skipped，退出 0。使用實際 VoiceGatewayBoundary，模擬資料庫邊界，未接電信或真實媒體。

同一基線的 [PG16 job](https://github.com/ajoe734/travel-ai-platform/actions/runs/50799643441/job/156770198307) 為 1191 passed、4 failed、1 xfailed、0 skipped，退出 1。voice_binding 仍缺共用 migration，兩種電話各有首次寫入及升級版號檢查失敗。dev 1bc41ea0325f15489697ee1978a99b8f9d5929ae 仍止於 0015。

### 0016 回歸（voice_binding）

依本卡新增寫入範圍保留 0006，新增 db/migrations/0016_voice_transport.up.sql 和 .down.sql。兩個方向都在同一 ALTER TABLE 取代並驗證 voice_session_transport_check。降版遇到不相容的通話，PostgreSQL 拒絕整個變更，db.migrate.downgrade 不會執行後續版本刪除。保留 0016 和原始通話供查核，不可改寫成 SIP_TEST。repository-validation.yml 空庫與重建兩處均核對 16 版。

原提交 abf94d3de503a265e33bff0d87fb5d96c4900ad6 的 [PG16](https://github.com/ajoe734/travel-ai-platform/actions/runs/50801412892/job/156776199370) 為 1191 passed、4 failed。正常合併 dev 248fb996b20d5be68c51745360829a13e1599fac 後，98b57ddcc9801e0df8146b7dd475483b7a189b46 的 [重現](https://github.com/ajoe734/travel-ai-platform/actions/runs/50803400624/job/156782966835) 為 1196 passed、4 failed。兩次皆退出 1。

修復提交 609c8ae921f37b939766a8b31c5076146aa76e78 在 Ubuntu 24.04、Python 3.12.3、PG16 的 [pytest tests/db -v](https://github.com/ajoe734/travel-ai-platform/actions/runs/50803519086/job/156783373625) 為 1200 passed、0 failed，退出 0。三次皆 0 skipped、1 xfailed，唯一預期失敗是 tests/db/full_v1_acceptance/test_transfer_timeline_evidence.py 的 test_history_receipt_gap，工作台歷史接通收據仍未驗收。

| tests/db/full_v1_voice/test_thread_binding.py | 修復前 | 修復後，SIP_TRUNK 和 PBX_ARI_EXTERNAL_MEDIA 各一例 |
| --- | --- | --- |
| test_native_phone_persists_and_replays_without_transport_substitution | 兩例首次 INSERT 遭 0006 拒絕 | 兩例 PASSED。跨交易取得同一 session，拒絕其他三種傳輸，案件和訂單數不變。 |
| test_populated_voice_upgrade_and_refused_downgrade | 兩例升版回傳空清單 | 兩例 PASSED。保留 WEBRTC 和 SIP_TEST 降至 0015，拒絕電話後再升版。寫入電話後降版觸發指定 CHECK，三表快照和版本不變，原通話可重播。 |

同版 [lifecycle](https://github.com/ajoe734/travel-ai-platform/actions/runs/50803519086/job/156783373605) 依序核對 16 → 0 → 16，[非 DB](https://github.com/ajoe734/travel-ai-platform/actions/runs/50803519086/job/156783373183) 4011 passed。Linux Python 3.12.3 本機執行 `/tmp/fvenv/bin/python -m pytest tests/full_v1/voice tests/full_v1/conversations -q --disable-warnings` 為 657 passed，均 0 failed、0 skipped。`python3 scripts/validate_repository.py` 和 `git diff origin/dev...HEAD --check` 均退出 0。開頭驗收表的 barge_in、media_rights 和 gateway_tests使用 test_travel_gateway_pg.py 五例，均 PASSED，供應商回應為合成資料。最終候選同版檢查另見 PR 與 handoff。

### 停寫後語音提案仍會送出（DEV-FIX-2F105EA692F92339）

ace4d6d39d9667727af1a341472243f44fa542c7 只加測試，產品碼與 a3de9f6b84e5940059c8cb3cd7816923494fb60e 相同。Linux Python 3.12.3 執行 /tmp/fvenv/bin/python -m pytest tests/full_v1/voice/test_travel_gateway.py -q，1 failed、14 passed，退出 1。VOICE 為 STOPPED 時，合成供應商仍收到一次送出。同一提交的 [hosted 檢查](https://github.com/ajoe734/travel-ai-platform/actions/runs/51292961748)以 PostgreSQL 16 重現相同結果，DB 1 failed、1350 passed，非 DB 1 failed、6600 passed，兩個工作都退出 1，失敗的只有這兩個新案例。

修正後 GatewayStore 與 ThreadRuntime 共用 services/ops/canary.py 的 canary_open。TravelGateway.ingest 先經 GatewayStore.turn 判定，關閉時拋出 CanaryClosed，此時 boundary 尚未保留業務鍵或 call_id。execution 的 read 在每次重讀時再判定一次，含提交交易內的最後一次。確定未送出才回報 REJECTED 與 CAPABILITY_UNAVAILABLE。原鍵已有收據時讀回原收據，其他例外與供應商逾時仍為 UNKNOWN。receipt.lookup 不受停寫限制。

boundary 會保留競態中被拒的業務鍵，同一程序恢復後只讀回舊拒絕，處理方式見[操作手冊](../../../../docs/operations/unified-conversation.md#語音閘道的工具呼叫)。本次沒有修改 connectors/voice_gateway/boundary.py，也沒有修改轉接、交還與錄音。原卡為 VOICE-E2E-TRAVEL-01，此修正不在其候選 867d35bb051211f51088048266e9557c6a30ea83 內。
