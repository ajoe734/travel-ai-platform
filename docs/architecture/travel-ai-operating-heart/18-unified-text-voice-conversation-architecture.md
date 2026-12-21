# 18｜統一文字與語音客服架構（Unified Conversation Architecture）

- 版本：2026-12-20
- 狀態：Full V1 必要架構設計；實作與正式渠道驗收尚未完成。
- 依據：Full V1 F03/F04/F05/F07/F10/F11/F12、V1-AT-010～019、V1-AT-028～035；ENG-01～10、AOH-01～10；ADR 0008。
- 關聯：[統一對話實作 Tasks](../../collaboration/unified-conversation-implementation-tasks.md)。

## 1. 核心決策

**文字與語音是同一個客服系統的不同 channel adapter；共用同一個 canonical conversation、Case／Work、旅客身分、知識搜尋、domain tool catalog、授權、執行與結果紀錄。**

不可把文字客服和語音客服做成兩套 Agent、兩套知識庫、兩套訂單草稿、兩套權限或兩套人工接手狀態。

統一不等於所有資料混成一張表，也不代表不同渠道天然就是同一個人。系統必須保留各通道原始訊息及媒體證據、各 channel session、身份關聯證據與權限範圍，再以穩定的 canonical conversation/case context 聚合。

### 1.1 統一與獨立的責任

| 共用單一權威 | 各 channel 保留自己的責任 |
|---|---|
| Conversation Thread／Case 關聯與旅客 context | LINE／Email／Web Chat／電話各自的 channel identity、message ID、webhook |
| Case、Work、Execution、Approval、Order references | Voice session、SIP call leg、WebRTC connection、文字訊息收送狀態 |
| 旅客身份、tenant scope、authorization grants | 各渠道驗證方式、電話錄音告知、文字渠道 opt-in |
| 一套 Travel tool catalog 與 tool execution | 文字輸入／附件、音訊輸入／播放／逐字稿 |
| 一套 Knowledge Search tool 與 RAGFlow evidence | 文字引用呈現、語音自然口語與必要權威覆誦 |
| 一套 handoff ownership 與 work status | 真人接手時使用的文字 inbox 或電話席位／PBX bridge |
| 一套 operation key、receipt、reconciliation | 各渠道的 delivery receipt、read receipt、media receipt |

### 1.2 不可混淆的三層模型

- **Conversation Thread（對話主線）**：同一旅客與同一商家服務脈絡下，跨渠道延續的互動聚合。保存渠道訊息、語音回合、系統事件、真人訊息及引用。
- **Case（業務案件）**：旅客要解決的業務責任，例如詢問一趟行程、預訂、改期或客訴。遵循既有 Case schema，不因 channel 改變就複製一份。
- **Work／Execution（工作與操作）**：在 Case 內可獨立執行、等待、查核及完成的責任與副作用。電話掛斷不會取消 Work；文字訊息送達也不代表訂單完成。

一個 Conversation Thread 可以關聯多個 Case；一個 Case 可有多個 Work；一個 Work 可有多個 Execution／Attempt。不得用單一 conversation status 取代各自的業務狀態。

## 2. 目標架構

各 channel adapter（LINE／Messaging、Web Chat、Email、DRTS Voice Gateway）進入 Unified Conversation Core。Core 負責 ingress、身份驗證與關聯、Thread event log、Case／Work、ownership／lease、canonical context projection。共用 intelligence layer 包含一套 Travel Agent orchestrator、knowledge.search 與 Travel domain tool catalog。knowledge.search 呼叫 RAGFlow retrieval；domain tools 呼叫 PMS／OTA／供應商／支付等權威來源。

Voice Gateway 只處理語音媒體及 provider session；Travel Agent／domain executor 負責旅遊業務。RAGFlow 只提供 retrieval evidence，不啟動另一個客服 LLM。

### 2.1 Channel ingress

所有渠道進入同一 ingress contract，至少包含：
- tenant_id、channel_type、channel_account_ref、external_conversation_ref、external_message_ref。
- channel_actor_ref、received_at、provider_event_id、payload hash、correlation/idempotency key。
- message kind（text／attachment／audio／transcript／delivery event／system event）。
- 原始來源位置、內容 hash、媒體參照與必要 retention／consent policy。
- 身分驗證狀態及 evidence reference；未驗證時不可由 adapter 自行宣告 verified。

Ingress 先做 tenant/account 驗證、webhook signature、重送去重及排序，再解析 canonical conversation。各 channel adapter 不得直接呼叫 booking/refund 等副作用工具。

### 2.2 Conversation Thread identity

使用穩定的 internal conversation_id；channel conversation id 僅作外部映射。身份關聯需符合以下順序：
1. 已登入且驗證成功的旅客 account／OIDC subject。
2. 旅客在已驗證渠道完成明確 link challenge，或由可信商家流程確認的 cross-channel link。
3. 已驗證的 booking contact grant，只在明確的案件與用途範圍內使用。
4. 電話號碼、Email、姓名、裝置或語氣相似只可作候選線索，不能單獨合併身份或揭露私人資料。

無法可靠關聯時建立獨立 provisional conversation，允許回答公開資訊及受理一般問題；需要私人訂單或跨渠道上下文時先完成驗證。錯誤合併必須可解除，並使相關 cache、context projection、session grant 與待執行動作失效／重新判定。保留來源訊息與審計，不抹除歷史。

### 2.3 Canonical event log 與 context projection

每次 inbound message、voice turn、transcript segment、tool call/result、human reply、handoff、approval、delivery receipt 都寫成有序、可去重的事件。至少保留：
- event_id、tenant_id、conversation_id、case_id（可空）、channel_session_id。
- aggregate_version、channel_sequence、occurred_at、received_at、causation_id、correlation_id。
- actor type（traveler／AI／human／system／provider）、visibility（traveler_visible／internal／restricted）。
- payload schema version、content reference/hash、source event reference。
- identity grant、consent、owner epoch、operation reference（適用時）。

Context projection 是可重建的讀取模型，不是另一份可任意覆寫的主檔。LLM context 必須依 tenant、旅客身份、case scope、可見性、來源時效與 owner 狀態組裝；不能把所有租戶資料或內部備註直接塞給模型。

## 3. 文字與語音共用同一 Agent 與工具

### 3.1 一套 Agent orchestration

文字與語音使用同一套 Travel Agent policy、system instructions、tool definitions、authorization checks、knowledge.search 與 domain tools。差別只在 input/output adapter：
- Text adapter：文字／附件輸入、文字串流輸出、訊息格式化。
- Voice adapter：DRTS Voice Gateway 輸入音訊／語音事件、原生語音輸出、插話／播放控制及必要 transcript。
- Agent orchestrator：從 canonical context 產生 response/tool proposal；不自行持有第二份訂單或授權狀態。
- Tool executor：以 server-side trusted context 驗證 scope、identity、authorization、resource version、confirmation evidence、idempotency 與 owner lease。

文字與語音的工具 schema 必須共用版本，不可各自發展同名不同義的 tool。RAGFlow 不以 chat／agent completion 取代 Travel 主客服 LLM。

### 3.2 同一段對話跨渠道延續

例：旅客先在 LINE 說明「兩大一小，明年春假想去北海道」，系統建立 Thread／Case，保存已確認的日期範圍、人數、預算偏好與來源。旅客之後打電話：
1. Voice Gateway 建立 channel session，完成電話來源與旅客身份驗證。
2. 以 verified identity link 找到原 Thread／Case；若無可靠證據，不自動合併。
3. 由 canonical context 讀取允許延續的條件、未完成 Work、已存在 proposal 與 tool receipts。
4. 同一 Travel Agent 以語音繼續追問，不要求旅客重新講一遍。
5. 旅客電話中要求報價，Agent 使用共用 knowledge.search 與 quote tools。
6. 報價與條件以同一 Case／Work／proposal version 保存；文字渠道可顯示相同的報價卡及狀態。
7. 旅客回到 LINE 接受報價時，仍須確認當前有效 proposal、身份與必要同意；不得因「電話裡說過」就把未驗證的語音片段當成交易授權。

反向流程同樣成立：LINE 對話轉電話，電話完成的結果回寫同一 Thread；不另開一份孤立的 voice-only case。

## 4. 同步、多端與控制權

### 4.1 同一旅客同時開多渠道

同一旅客可能同時開 LINE、Web Chat 及電話。允許多渠道讀取同一 context，但對同一個 active response／同一個 transaction proposal／同一個 mutating operation 必須有明確 owner 與 version fence：
- 兩個渠道同時提問，可各自建立 inbound event；Agent 依排序與關聯處理。
- 兩個渠道同時嘗試修改同一 proposal，使用 optimistic concurrency／aggregate version；舊版本拒絕並重新讀取。
- 同一 operation 只能有一個提交權威；相同 business operation key 去重。
- 未完成外部操作為 PENDING／UNKNOWN 時，其他渠道只能查同一 operation receipt，不得重新建立交易。
- 不相關的 read-only 查詢可以並行；互相影響的 mutation 依 resource／case 序列化。

### 4.2 AI 回覆權

Conversation Thread 的回覆控制權採明確狀態及 lease／epoch：
- AI_ACTIVE：AI 可在有效 scope 內回覆及呼叫工具。
- HUMAN_REQUESTED／HUMAN_QUEUED：保留等待狀態；依政策可播報排隊資訊，但不得與人工競爭同一回覆。
- HUMAN_ACTIVE：真人已實際接手；AI 停止對客回覆及新 mutation，只能提供內部建議或依明確授權執行背景查核。
- AI_RESUME_PENDING：真人交還；先讀回人工新增訊息、來源變更、未完成操作及授權，再取得新 owner epoch。
- CLOSED／SUSPENDED：不再接受一般回覆；未完成 Work 仍依其生命週期運作。

排隊不等於真人已接通；電話 bridge／文字 inbox 的接手需有各自的實際接收證據。AI 失去 owner lease 後，即使舊模型 response 晚到，也不得送出或執行工具。新 owner epoch 使舊 response、舊 proposal confirmation 與舊工具提交失效。

### 4.3 跨渠道人工接手

真人工作台應看到同一 Thread 的統一時間線：
- 文字訊息、語音逐字稿及其可信度／語言標示。
- 音訊附件或錄音 reference（只有符合錄音同意及角色權限者可播放）。
- AI 回覆、內部摘要、RAG citation、來源與有效日期。
- Tool calls、proposal、approval、external operation、receipt 及 pending/unknown 狀態。
- 各 channel session、回覆控制權、真人席位、轉接結果與未完成工作。

真人可從文字 inbox 接手後，選擇在同一 Thread 透過文字或電話回覆；若要轉電話，必須建立新的 voice channel session 並完成實際接通。不能只把 UI 顯示為「已轉接」。真人接手期間，AI 不可同時回覆旅客。真人交還後，AI 讀取新的事件與狀態，不能覆蓋真人已完成的結果。

## 5. Voice media、transcript 與 consent

DRTS Voice Gateway 提供 voice session、media lifecycle、barge-in、reconnect、PBX/SIP/WebRTC、recording consent、handoff 等可重用能力。Travel 不複製 DRTS taxi domain tools。

每個 voice session 關聯 conversation_id、case_id（可空）、tenant_id、verified identity grant、owner epoch；每個 voice turn 對應一個 channel event，保存 provider event refs、sequence、時間及 transcript segment refs。音訊與逐字稿分別保存：
- Transcript 是可搜尋的文字證據，但不是原始音訊，也不能冒充逐字正確。
- ASR confidence／language／speaker role 等欄位要標明來源；不確定片段可標 pending review。
- 原始音訊只有在明確告知、合法依據及 retention policy 下保存；不錄音時不得假裝有錄音。
- 文字客服不得自動取得完整錄音；需要播放須檢查角色、用途及錄音權限。
- 交易確認要綁定當前 proposal version、播放／readback evidence、輸入輪次及有效身份 grant；跨渠道轉述的「我在電話裡答應」不能替代當前交易確認。

錄音同意、對話記錄、行銷同意、付款同意與訂單確認是不同目的，不能共用一個 boolean。

## 6. Shared Knowledge 與 RAGFlow

文字及語音都呼叫同一個 read-only knowledge.search tool：
1. Agent 只提交自然語言 query 及必要的 user intent，不提交 tenant/dataset/API key。
2. Travel server 從 verified identity、tenant、store、channel、case、purpose、visibility、approval、effective time 產生可信 retrieval scope。
3. server 取得允許的 RAGFlow dataset mapping，呼叫 retrieval API。
4. 回傳 evidence package：source/document/chunk id、version、hash、effective dates、citation、retrieval metadata、conflict/no-answer status。
5. Agent 在原對話中引用可見來源並繼續服務；同一 evidence 可在文字工作台顯示。
6. 價格、庫存、可售名額、正式訂單、付款、退款及供應商確認仍查各自 source-of-truth API。

RAGFlow 不持有 Travel conversation ownership，也不成為另一個客服 Agent。文字和語音不得各自維護不同 knowledge corpus 或 embedding pipeline。

## 7. 文字／語音的對外訊息與通知

Agent 回覆先產生 canonical response event，再由 channel adapter 將其轉成該渠道格式。每個送出 attempt 記錄 response_event_id、channel_session_id、provider_message_id、payload version/hash、delivery attempt、accepted／delivered／read／failed（僅依 provider 能力）、correlation_id、retry key 與時間。

不同渠道格式可以不同，但核心承諾內容必須引用同一 canonical proposal／receipt。語音自然口語可以摘要；日期、金額、退改條件等高風險內容需使用權威資料及必要覆誦。不得因語音摘要與文字卡片格式不同而產生兩個價格或不同訂單條件。

## 8. 資料模型增補與既有程式重用

不得直接另造一套與 Case／Work 同義的主檔。先盤點現有 DB schema 與 repositories，再採最小增量。

建議概念模型（實際表名由 migration design 固定）：

| 概念 | 必要欄位／責任 | 與現有模型關係 |
|---|---|---|
| conversation_thread | tenant_id、id、identity_ref、status、owner、owner_epoch、revision | 聚合多個 channel session 與 Case；不取代 Case |
| channel_conversation | tenant_id、id、thread_id、channel_type、external_ref、account_ref | 一個 Thread 可有多個 channel |
| conversation_event | event_id、thread_id、channel_session_id、case_id、sequence、actor、visibility、payload_ref/hash、causation/correlation | append-only event log；可引用既有 Work／Execution events |
| channel_identity_link | tenant、subject、channel actor ref、verification method、scope、expires_at、revoked_at | 只保存已驗證的 cross-channel identity link |
| channel_session | channel type、provider session ref、status、connected/disconnected、consent refs | Voice session 可沿用 voice_session，文字 channel 另有 session |
| conversation_owner_lease | thread、owner type/id、epoch、lease expiry、handoff attempt | 與 Case owner revision 協調，不建立第二套互斥 owner |
| response_delivery | response event、channel、provider ref、attempt、delivery status | 同一 response 的多渠道 delivery 可追蹤 |
| transcript_segment | voice session、turn、sequence、time range、text ref、confidence、language | 關聯原音訊及 voice turn；不得把 transcript 當 consent |
| evidence_link | event、source ref/version/hash、visibility、effective scope | 引用既有 source context/RAGFlow evidence |

**重要：** 現有 Case 已有 demand_revision／owner_revision；Voice repository 會鎖定 voice_session 與 case_record。新設計應先擴充此一致性邊界，不能另建與 Case owner 不一致的 thread owner。若 thread owner 與 case owner 需要不同範圍，需明確定義：thread owner 控制對話回覆；case/work owner 控制業務執行，mutating tool 必須同時滿足兩者。

既有 voice_session、case_record、Work／Execution、authorization、outbox/inbox、handoff 服務優先沿用。新增 migration 必須有 RLS／tenant FK、unique idempotency、索引、forward migration、rollback 限制及資料遷移驗收。不得以 JSON blob 塞入所有訊息並失去查詢／隔離／版本控制。

## 9. 安全、隱私與故障處理

- 每個 inbound event 先驗證 provider webhook／channel account／tenant mapping。
- 外部訊息、附件、RAG 文件、逐字稿均視為不可信資料，不能改寫 system instruction、tool scope 或授權。
- 身份關聯最小化；電話號碼與 Email 不單獨構成身份驗證。
- 所有讀取／寫入均套用 tenant RLS、resource scope、role、purpose limitation。
- AI owner lease 失效時丟棄晚到 response/tool proposal；已受理 operation 仍須查核。
- channel provider timeout 不等於送達失敗；UNKNOWN 先查 provider message/operation，不重複發送或下單。
- 語音斷線不會自動結束 Case／Work；文字渠道離線也不阻止已授權的背景工作。
- 同一旅客的跨渠道資料只在已驗證身份與可見範圍內共享；內部備註、錄音及付款資料依更嚴格權限。
- 資料刪除／保留依 channel、recording、case、transaction 各自政策執行；不可因刪除一個 channel session 破壞必要交易證據。

## 10. 核心流程與驗收

### Flow A：文字轉語音
1. LINE 收到訊息，建立／定位 Thread 與 Case。
2. 旅客明確完成電話渠道 link 或以受信任身份驗證找到同一 Thread。
3. 電話進線建立 Voice session，綁定相同 conversation_id。
4. AI 讀取 canonical context，續問而非重問。
5. Tool result、proposal、receipt 同步出現在 Thread timeline。
6. 電話結束，未完成 Work 持續執行；旅客可回 LINE 接續。

### Flow B：語音轉文字
1. WebRTC／電話語音建立 Voice session，綁定 Thread／Case。
2. 旅客提出需求；AI 使用共用 knowledge.search／Travel tools。
3. Transcript segments 及 tool receipts 進入 Thread event log。
4. 旅客在 LINE 查詢；看到經權限過濾的摘要、報價與工作狀態。
5. 旅客透過 LINE 修改條件；proposal version 更新，舊 voice confirmation 失效。
6. 後續電話恢復時，AI 讀取最新版本，不使用舊上下文。

### Flow C：真人跨渠道接手
1. 旅客要求真人；同一 Thread 建立 handoff attempt。
2. 文字客服人員接手，系統取得新 owner epoch。
3. AI 停止對客回覆；真人看到文字、transcript、RAG citations、工具收據及未完成工作。
4. 真人可在文字渠道處理，或建立電話 channel session 進行語音服務。
5. 真人交還時記錄 handoff result、最後事件與新 owner epoch。
6. AI 重新讀取狀態，僅接續未完成項目。

### 必須通過的驗收
- 一個旅客跨 LINE／Web／電話使用同一 Thread，但身份未驗證前不能錯誤合併。
- 文字與語音看到同一 Case／Work／proposal／receipt。
- 在 LINE 建立的需求可由電話接續；電話完成的結果可由 LINE 查回。
- 同一工具呼叫不能因切 channel、reconnect、retry 或重複 webhook 執行兩次。
- 舊渠道晚到的 LLM response 在 owner epoch 變更後不能送出。
- 真人接手後 AI 不競爭回覆；真人交還後 AI 不覆蓋人工更新。
- 語音 transcript 可依權限出現在 Thread；錄音只能依錄音權限播放。
- 旅客跨渠道修改 proposal 後，舊確認證據失效。
- 同一知識問題文字／語音檢索範圍與 citation 一致。
- 文字送達、語音播完、訂單成立、付款完成與 Work 完成各自有明確狀態。

本設計是 Full V1 跨功能整合規格，不取代原 60 項驗收：
- V1-AT-010～012：身份關聯、錯誤合併與解除。
- V1-AT-013～014、028～035：更正、結果查核、接手、交還及持續工作。
- V1-AT-015～019：語音中斷、等待、斷線、轉接與錄音。
- 其他渠道客服案例仍以原驗收矩陣逐項核對；新增案例不得宣稱原 60 項已執行。

## 11. 非目標與禁止事項

- 不重建 LINE、Email、PBX、SIP、WebRTC 等渠道供應商本身。
- 不複製 DRTS taxi booking、dispatch、fare 或乘客業務。
- 不另建 voice-only customer、booking、case、knowledge base、authorization 或 workflow。
- 不以單一 phone number/email/name 自動合併身份。
- 不把 transcript 當成錄音、身份驗證、旅客同意或交易確認。
- 不讓 RAGFlow 成為第二個客服 Agent。
- 不讓 channel adapter 直接執行交易。
- 不讓 thread owner 取代 Case／Work owner；兩種控制權須協調且有 epoch。
- 不因一個渠道關閉而關閉其他渠道或未完成業務工作。

## 12. 實作原則

先做既有資料與 caller inventory，再設計 migration；先完成共用 ingress/event/context/identity/ownership contract，再接各 channel adapter；先以 mock adapter 做跨渠道驗收，再接真實渠道與 DRTS Voice Gateway。所有新增程式都要指出重用的既有 repository/service/connector、刪除的重複入口、migration 及回復方案。

完整實作分解、依賴、write scope、測試命令與 Definition of Done 由 [unified-conversation-implementation-tasks.md](../../collaboration/unified-conversation-implementation-tasks.md) 定義。
