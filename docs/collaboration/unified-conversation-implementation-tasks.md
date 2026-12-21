# 統一文字與語音客服：工程實作 Tasks 與驗收規格

- 版本：2026-12-20
- 狀態：供 Supervisor／HerdR 派工的工程規格；不是已派工或已完成紀錄。
- 架構依據：[18 統一文字與語音客服架構](../architecture/travel-ai-operating-heart/18-unified-text-voice-conversation-architecture.md)。
- 既有依據：ENG-01～12、AOH-01～10、DRTS-VOICE-REUSE-01、RAG-ENGINE-01、RAG-VOICE-TOOL-01、VOICE-E2E-TRAVEL-01、Full V1 60 項驗收。
- 核心規則：本文件 UCV-xx 是 task spec reference，不是新的 runtime task ID。Supervisor 必須映射既有 canonical tasks，或確認無既有卡且有權限後才建立新卡；不得建立第二套任務板。

## 1. 目標與完成定義

完成後，文字與語音客服共享同一個 Conversation Thread、旅客身份關聯、Case／Work／Execution、Agent orchestration、knowledge.search、Travel domain tools、授權、工具結果及人工接手控制權。

完成不等於兩個 channel 都能各自聊天；必須證明跨渠道接續、同一業務結果、身份安全、單一操作權威及真人接手沒有競爭回覆。

### 1.1 不可違反的架構不變量
1. 一個 canonical Thread 聚合多個 channel conversation/session；外部 channel id 不是內部主鍵。
2. Case 是業務案件；Thread 不是 Case 的替代名稱。
3. Work／Execution 獨立於 channel session；掛電話不會取消未完成工作。
4. 文字與語音使用相同 Travel tool schemas、authorization、idempotency 與 receipts。
5. 同一 mutation 只有一個有效提交權威；跨渠道重試先查原 operation。
6. 電話號碼、Email、姓名不能單獨建立 verified identity link。
7. Human ownership 變更增加 owner epoch；舊 AI response／tool proposal 不得送出或執行。
8. RAGFlow 只回 evidence；不另起客服 LLM。
9. transcript 不等於原始錄音、同意或交易確認。
10. 正式價格、庫存、訂單、付款、退款只查權威來源，不由 RAG 或對話記憶推測。

## 2. 任務地圖與依賴

UCV-01 Existing data/caller inventory
  ├─ UCV-02 Canonical thread/event contracts
  │   ├─ UCV-04 Ownership/lease/handoff
  │   ├─ UCV-05 Unified context + Agent tool orchestration
  │   └─ UCV-06 Channel ingress + idempotency
  │        └─ UCV-07 Text adapter integration
  ├─ UCV-03 Identity link and verification
  │   └─ UCV-05
  ├─ UCV-08 DRTS Voice Gateway adapter
  └─ UCV-09 Shared knowledge.search / RAGFlow
       └─ UCV-11 Cross-channel E2E and recovery
UCV-05 / 07 / 08 / 09
  └─ UCV-10 Unified human workbench timeline
       └─ UCV-11
UCV-11
  └─ UCV-12 rollout, observability and retirement

可平行工作：UCV-03、UCV-06 可在 UCV-02 契約 freeze 後分開實作；UCV-07、UCV-08 可在共用 contract 穩定後平行，但 domain tools 只有一個 owner；UCV-09 可與 UCV-07／08 adapter 開發平行。DB migration、canonical contracts、owner/lease、Agent execution boundary 各指定單一 writer。

## 3. 每項 Task 的工程規格

### UCV-01｜既有資料、程式入口與跨專案重用盤點

**目的：** 防止在現有 Case／Voice／Conversation／Handoff 上另造同義系統。

**讀取範圍：**
- Travel：db/migrations、db/repository/{case,work,voice,outbox_inbox}_repository.py、services/voice、services/conversations、services/authorization、connectors、specs/domain、specs/voice。
- DRTS：voice-media-worker、dialogue、native voice route、PBX、recording、handoff、tool executor、CI/deploy/secret/observability。
- 現有 PR #23、#25、#26 及 DRTS-VOICE-REUSE-01 的實際 merge/head/CI，不沿用過期報告作當前狀態。

**交付：** caller/callee/import/dependency graph；現有表、FK、RLS、unique keys、event/outbox、owner revision map；Text／Voice 正式入口與 provider 清冊；DRTS reuse/extract/replace/retain/remove matrix（含 license、deploy、secret、CI、rollback）；重複程式與廢入口清單及 caller 證據。

**驗收：** 每個新增元件指出取代或呼叫哪個現有能力；無未解的第二套 Case／Work／authorization／Agent runtime；PR #23/#25/#26 的既有能力不重做。

**禁止：** 只 grep 檔名就判定可刪；複製整份 DRTS worker 形成長期 fork；把 DRTS taxi domain 帶進 Travel。

### UCV-02｜Canonical Conversation Thread 與 Event Contract

**目的：** 固定跨渠道共用資料模型，不讓 channel adapter 各自定義 conversation。

**交付：**
- ConversationThread、ChannelConversation、ChannelSession、ConversationEvent、ResponseDelivery、TranscriptSegment、EvidenceLink 的 schema/contract。
- Event envelope：tenant、thread、channel/session、case、actor、visibility、sequence、aggregate version、causation/correlation、payload schema version、content ref/hash。
- Thread ↔ Case 關聯規則；一 Thread 多 Case、一 Case 多 Work、一 Work 多 Execution。
- Append-only event log 與可重建 context projection 的一致性規則。
- 事件去重、順序、重放、刪除／保留策略。

**實作約束：** 先讀現有 Case／Voice／Work schema 與 migration；優先擴充，不新增同義欄位。新 migration 包含 tenant FK/RLS、索引、unique constraints、forward migration、rollback/forward-fix 說明。不可將所有內容塞進不可查詢 JSON blob；原始渠道訊息、transcript、AI response、human response、tool receipt 分開記錄。

**驗收：** 同一 Thread 可有 LINE + Web + Voice sessions；Thread 不取代 Case；事件可依 sequence 重播重建相同 projection；跨 tenant FK 不可能成立；duplicate provider event 不產生第二筆業務操作。

### UCV-03｜跨渠道身份驗證與 Identity Link

**目的：** 讓旅客能跨渠道接續，但不因相同電話或 Email 就誤合併個資。

**交付：** ChannelIdentityLink schema（tenant、subject、channel actor、verification method、scope、verified_at、expires_at、revoked_at、evidence_ref）；link challenge 流程；provisional/verified identity 分流；unlink/revoke、錯誤合併修復、context/cache/session grant invalidation；booking contact grant 的最小範圍跨渠道使用規則。

**驗收：** 同一 phone/email/name 但未驗證不得自動合併；未驗證渠道不可讀私人訂單、付款、地址、錄音或內部備註；驗證後只可存取 grant 指定 tenant/resource/purpose/expiry；revoke 後舊 session/context/tool proposal 不能繼續使用；錯誤合併可拆分且保留審計。

### UCV-04｜統一回覆控制權、Owner Lease 與 Handoff

**目的：** 避免文字 Agent、Voice Agent、真人同時回覆或執行。

**交付：** Thread reply owner 與 Case/Work execution owner 範圍定義；owner_epoch、lease expiry、claim/release、handoff attempt、human accepted/connected evidence；text inbox claim 與 voice PBX bridge／seat claim adapters；late response fencing；human resume/release flow。

**驗收：** HUMAN_ACTIVE 時 AI 不得送出旅客可見訊息或新 mutation；排隊不等於接通；未取得 provider/inbox 證據不能標 connected；真人交還後 epoch 遞增，AI 先讀回人工更新再接續；舊模型 response 在 owner 變更後抵達必須丟棄；voice disconnect 不會釋放真人仍持有的 thread owner。

### UCV-05｜Canonical Context 與單一 Agent／Tool Orchestration

**目的：** 文字與語音共用同一個 Travel Agent 決策與工具契約。

**交付：** canonical context builder（tenant、verified subject、thread、active case/work、latest events、open proposals、receipts、source/evidence、owner epoch）；共用 Agent request/response/tool schemas；共用 Travel tool catalog；response/tool proposal 綁定 thread version、case/work revision、owner epoch、identity grant；tool result event 回寫 Thread 並投影到既有 Case／Work。

**驗收：** 同一需求從 LINE 轉 Voice 不重建 case 或重問已知條件；voice/text tool schema、authorization、idempotency 相同；LLM 不能自帶 tenant、identity grant、owner epoch、confirmed flag 或任意 resource id 擴權；context projection 可重建；不新增 voice-only/text-only agent 或第二套 booking workflow。

### UCV-06｜統一 Channel Ingress、事件排序與冪等

**目的：** 將 LINE/Web/Email/Voice 訊息事件送入同一 event pipeline。

**交付：** ChannelAdapter interface（verify_signature、normalize_event、resolve_channel_account、persist_inbound、acknowledge_provider）；provider event id + payload hash 去重；received_at／occurred_at 分離；亂序、重送、webhook retry、provider timeout；attachment/audio refs 與 retention metadata；outbound response event 與 channel delivery attempt 分離。

**驗收：** 重複 webhook 只產生一個 canonical event；亂序不覆蓋更新 proposal；ACK timeout 後先查原事件／送達狀態；adapter 不可直接呼叫交易 mutation；tenant/account mismatch 在入庫前拒絕。

### UCV-07｜文字渠道接入統一 Thread

**目的：** 將現有文字客服接入 canonical thread，不另建 text-only conversation state。

**交付：** LINE/Web/Email/OTA messaging adapters inventory；inbound/outbound 映射 ConversationEvent/ResponseDelivery；UI 讀取同一 Thread timeline、Case/Work/receipt；verified link 與 provisional flow；delivery/read receipts capability matrix。

**驗收：** 原文字客服功能保留且可追來源；同一 Thread 切換渠道不丟 Case/Work；人工接手後 AI 不競爭回覆；provider 不支援的 read receipt 不偽造；mutation 仍經 shared executor。

### UCV-08｜DRTS Voice Gateway Adapter

**目的：** 重用 DRTS 語音 transport/runtime，將 voice event 接入 Travel canonical Thread。

**交付：** DRTS 固定 SHA reuse matrix、shared package/service boundary、API/event contract；VoiceSession ↔ ChannelSession ↔ ConversationThread/Case binding；native voice turn、transcript segment、barge-in、media event、tool result correlation；PBX/SIP/WebRTC admission、recording consent、handoff result adapter；DRTS/Travel contract test harness。

**驗收：** voice session 定位同一 Thread 且 tenant/session/identity scope 正確；同一 Travel tool result 可在 voice response 與 text timeline 顯示；barge-in 取消未送出的舊回覆但不回滾已受理 operation；disconnect/reconnect 不建立第二個 Case 或重送 transaction；recording consent／transcript／audio reference 分開；Travel 有自己的 provider/media acceptance。

### UCV-09｜RAGFlow 共用 Knowledge Search Tool

**目的：** 讓文字、語音及商家工作使用同一 RAG retrieval contract。

**交付：** RAGFlow dataset mapping、ingestion metadata、source hash/revision、approval/effective dates；server-side scope builder 與 retrieval adapter；knowledge.search read-only schema；evidence package（source/document/chunk/version/hash/citation/effective scope/conflict/no-answer）；同一 evidence ref 寫入 Thread event。

**驗收：** 文字與語音同一 query scope、citation rules；模型不能指定 tenant/dataset/API key/metadata filter；cross-tenant leakage=0；內部資料不出現在旅客 channel；即時價格/庫存/訂單/付款/退款不由 RAG 回答；RAGFlow unavailable 時回 unknown，不自製第二套 lexical/vector pipeline。

### UCV-10｜統一真人工作台與對話時間線

**目的：** 真人能在一個工作區看見並接手同一 Thread 的所有合法資訊。

**交付：** Timeline 包含 text、voice transcript、AI/human/system event、tool result、RAG citation、proposal、receipt；Thread header 顯示身份驗證程度、tenant、channel sessions、owner、owner epoch、active case/work；audio playback 依 consent/role/purpose/retention 控制；human claim/release、文字回覆、電話轉接、AI resume；內部備註、旅客可見訊息、restricted audio/PII 分層。

**驗收：** 人工接手可看到必要上下文但不會看到未授權錄音／其他租戶資料；人工回覆保留真人 actor；電話轉接有真實 connected evidence；交還後 AI 讀回人工新增事件與未完成 Work；Timeline 可由 event log 重建，無 localStorage 作正式資料源。

### UCV-11｜跨渠道端到端、競態與故障驗收

**必測情境：**
1. LINE 開案 → 電話續談 → LINE 收報價。
2. 電話詢價 → LINE 修改日期 → 原 proposal 失效 → 新報價。
3. LINE 人工接手 → Voice AI 晚到回覆被 fencing。
4. Voice 交易已 accepted → 斷線 → LINE 查原 receipt，不重訂。
5. 同一 webhook/message 重送與亂序。
6. 同一旅客多 channel 同時 mutation，舊 revision 被拒絕。
7. 未驗證 phone/email 不得讀取他人訂單。
8. 真人電話接通後 AI 停止回覆；真人交還後 AI 正確續接。
9. transcript 顯示於 timeline，但未授權人員不能播放錄音。
10. RAGFlow citation 在文字與語音回答一致；過期/撤回文件不命中。
11. RAGFlow timeout 不影響正式 booking/price API。
12. tenant A 的 channel identity、thread、dataset 不可存取 tenant B。

**驗收證據：** 同一 commit SHA、DB migration run、API/worker logs、provider receipts、channel event IDs、operation receipts、test results、負向案例結果；mock、fixture、loopback、真實 provider 分層標記。

### UCV-12｜逐步啟用、觀測、回復與舊入口退役

**交付：** tenant/channel feature flags；migration/backfill、event replay、reconciliation、rollback/forward-fix runbook；OTel traces/logs（thread_id、case_id、channel_session_id、event_id、owner_epoch、operation_ref，不含敏感內容）；指標（identity link、duplicate event、late response fenced、handoff、cross-channel continuation、tool duplicate、unknown receipt age、delivery latency）；舊 text-only/voice-only entrypoint caller inventory。

**驗收：** canary tenant 在單一 owner 下完成旅程；回退前先停新 mutation、查清 PENDING/UNKNOWN；事件與 projection 可復原；舊入口無 caller 且資料遷移安全後才刪除；監控可發現 AI/Human 同時回覆、跨租戶拒絕、重複 operation 與 unknown 逾期。

## 4. 跨任務 Write Scope 與單一 Writer

| 資產 | 單一主責 | 禁止 |
|---|---|---|
| DB migrations／Thread schema | UCV-02 owner | 多 agent 同改同一 migration |
| Identity link／verification | UCV-03 owner | channel adapter 自行標 verified |
| Owner lease／handoff | UCV-04 owner | voice 與 text 各建 owner state |
| Agent context／tool executor | UCV-05 owner | channel-specific tool schema fork |
| Ingress／idempotency | UCV-06 owner | 各 adapter 自行做不同去重策略 |
| DRTS voice reuse | UCV-08 owner | 長期複製整份 voice worker |
| RAGFlow adapter | UCV-09 owner | 第二套 RAG pipeline |
| Human timeline | UCV-10 owner | 前端自行維護另一份 conversation state |
| E2E／release | UCV-11/12 owner | 單一 CI 綠燈當完整驗收 |

每項 task 實際 write scope 由現場 Supervisor 依 canonical task metadata 授權；本表是建議責任邊界，不是自動授權。

## 5. 建議映射既有 canonical tasks

本文件 UCV 編號不可直接當新的 runtime task ID。先查現有 active/archive task：
- UCV-01 → OSS-01／OSS-02、DRTS-VOICE-REUSE-01。
- UCV-02 → ENG-01／ENG-02、AOH-01。
- UCV-03 → ENG-03、AOH-08、既有 authorization task。
- UCV-04 → ENG-03／ENG-05／ENG-10、AOH-06、DRTS-VOICE-REUSE-01。
- UCV-05 → ENG-01／03／05、AOH-03／06。
- UCV-06 → ENG-02／04／05、AOH-02／03。
- UCV-07 → ENG-06／08／10、AOH-02／03。
- UCV-08 → DRTS-VOICE-REUSE-01、ENG-10、VOICE-E2E-TRAVEL-01。
- UCV-09 → RAG-ENGINE-01、RAG-VOICE-TOOL-01、AOH-04。
- UCV-10 → ENG-06／10、AOH-06。
- UCV-11 → ENG-09／10、VOICE-E2E-TRAVEL-01、Full V1 acceptance。
- UCV-12 → ENG-09／12、AOH-10、OSS-02。

一張既有 canonical task 可承接多個 UCV spec refs；不得為每個編號建立重複卡。若現有卡範圍過大，Supervisor 可依既有 task governance 拆分，但須保留 parent/child、owner/reviewer、write scope、required acceptance 及原歷史。

## 6. 測試層級與必要指令

實際指令需以 repo 中的 pytest／CI／hosted Postgres 工作流為準，不得猜測存在的 test path。第一輪先盤點並補齊：
- Contract/schema unit tests：event envelope、identity link、owner epoch、response delivery。
- DB tests：tenant isolation、FK、RLS、unique idempotency、event replay、concurrent revision。
- Service tests：context projection、shared tool executor、handoff、identity revocation。
- Adapter contract tests：LINE/Web/Email/DRTS Voice event normalization。
- Integration tests：RAGFlow scope/citation、Voice Gateway tool bridge、real provider adapter。
- E2E journeys：UCV-11 的 12 個必測情境。
- Security tests：cross-tenant、prompt injection、identity mislink、unauthorized audio、late owner epoch。
- Recovery tests：duplicate webhook、provider timeout、UNKNOWN/PENDING、reconnect、rollback。

每個 PR 必須記錄實際執行命令、環境、commit SHA、測試數、pass/fail/skip、artifact refs。沒有跑的測試標 NOT RUN，不可推論通過。

## 7. Definition of Done

只有全部成立才能宣告 Unified Conversation 完成：
- [ ] UCV-01～12 所需工作均映射 canonical task，所有 required acceptance 有 owner/reviewer。
- [ ] 一個 Thread 可跨文字與語音 session 接續；不可靠身份不合併。
- [ ] Thread、Case、Work、Execution 的責任與狀態分開。
- [ ] 文字與語音共用同一 Travel Agent tool catalog、authorization、knowledge.search、operation receipts。
- [ ] DRTS Voice Gateway 有固定版本與可追溯部署／license／contract evidence。
- [ ] RAGFlow 已有固定 release/image digest、tenant isolation、holdout、citation、TCO evidence。
- [ ] 人工接手及交還具真實控制權證據；舊 AI response 被 fencing。
- [ ] 無重複預訂、退款、訊息或 tool mutation。
- [ ] 同一跨渠道 journey 的正式 provider、media、DB、API、UI 證據在同一 release SHA。
- [ ] Full V1 原 60 項驗收與新增跨渠道案例逐項有結果；未完成項目明列。
- [ ] 舊入口只有在 caller/data/rollback inventory 證明可安全退役後才刪除。

## 8. Supervisor 開工指令

1. 先讀架構文件與本 Tasks 文件，固定當前 dev/head SHA。
2. 讀 active task board 及 archive，查 ENG/AOH/DRTS-VOICE-REUSE/RAG 工作現有卡，不新建重複任務。
3. 以 UCV-01 先盤點 caller、表、migration、provider、CI 與現有 owner。
4. 將每張 canonical task 的 task_spec_ref、write_scopes、required_acceptance 更新為對應 UCV section，保留原 metadata/history，show 讀回。
5. 按 UCV-02→03/04→05/06→07/08/09→10→11→12 依賴派工；相同共享資產只設一個 writer。
6. 每完成一項，回填 PR/commit/CI/test artifact/環境/未完成依賴；文件存在或 mock 通過不等於正式完成。
7. 先在隔離測試租戶完成跨渠道旅程，再逐 tenant/channel canary；每次切換前核對 PENDING/UNKNOWN 操作。
