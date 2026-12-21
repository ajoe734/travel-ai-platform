# RAG-VOICE-TOOL-01 共用唯讀知識工具 1.1

基線為 `20f79438b604766cd37f6e74b75987b010219438`，保留 #307 的旅客入口與共用 schema。
規劃依據為 #27 的 `20d55580c830a55f6616b92825ba7850fe0ca8d8` 所載 UCV-09 與 ADR 0007–0009。
沿用 [RAG-ENGINE-01](ragflow.md) 的 RAGFlow v1.1.0、同步與 OSS-02 依據，未新增元件、資料表或供應商。

## 呼叫契約

模型唯一可傳的內容為 `{"tool":"knowledge.search","query":"入住時間為何？"}` 這類 [AgentOutput](../shared/thread-scope.schema.json)。
額外欄位或空白問題會在讀取授權之前被拒絕。問題字串僅作檢索文字，不能改寫查詢參數。

- 文字及語音以 [read_tools](../../../services/conversations/knowledge.py) 注入 `agent.run_turn(read_tool=...)`。
  `current` 重讀 AgentContext 與 DB 時間，`knowledge_access` 在每次短交易呼叫 `session_access`，使用同一份可信 View reader。
  由 session、當前 grant、案件、工作、Thread 版本與 AI lease 決定是否可讀。渠道取自 channel_session，旅客限 traveler_visible 的 guest_terms。
  ReadTools 將 binding、tool、result 交回原呼叫者。服務端留存完整結果，對旅客只引用通過內容政策的片段和引文，不展示映射、內部識別或供應商診斷。
- 商家以 [search_work](../../../services/source_context/knowledge.py) 綁定 StoreSession、選店版本、案件及未結束工作。
  只有 MANAGER／OPERATOR 可經此入口。可信 authorize 依登入者、工作和問題回傳 WorkPolicy，從 active_mappings 選取可見文件。
  internal／restricted 只在相應授權下允許 internal_note 或 guest_terms。商家結果留在原工作，不得轉交旅客 Thread。
- 兩者使用同一 search、RegisteredRetrieval 及 connector.retrieve。服務端提供帳號能力、已登記實例設定、憑證解析、服務、語言及靜態 predicate。
  實例、店、渠道、用途、可見性、授權清單、索引來源、核准、同意及有效期均須符合。外部 I/O 前結束資料庫交易，回傳後重新讀取。
  只使用 RAGFlow retrieval，無 chat、agent、備援搜尋或失敗重送。

## 結果及引用

KnowledgeResult 1.1 的 FOUND 附 source、document、source_revision、source_hash、核准及生效區間、chunk、chunk_hash、citation、retrieved_at 和 evidence_ref。
服務端 allow_evidence 必須核對整組引文與問題，只接受明確准許。片段與標籤均視為不可信資料。矛盾或無答案可保留 CONFLICT／NO_ANSWER，引用清空。
政策拒絕、惡意內容、能力停用、超時、隔離異常、授權或版本漂移回 UNKNOWN 且無引用。呼叫端可依政策轉人工。
價格、房況、名額、訂單、付款、退款由正式工具查詢。quote.lookup 與交易執行的原有授權流程不變。

回覆服務在原本的 AI 回覆交易中以 append_response 取代直接 append_event，傳入服務端保存的 turn、原 View reader 及已批准送出的 AI_RESPONSE。
追加前再驗 grant、owner、session 和來源，將 source_version.id 解析成 SourceRef 的來源帳號及外部版本。
事件 evidence_links 保留相同 evidence_ref 和片段雜湊，不附原文。主線版本或授權改變時拒絕追加，需重建當前投影。
此入口不發送訊息、不建立交易收據。既有事件只供歷史查核，不授予再次檢索的權限。

## 驗證及追溯

對應 FV1-SOURCES、FV1-EXECUTION、FV1-EXECUTION-TOOLS、RAG-ENGINE-01、DRTS-VOICE-REUSE-01、AOH-04、AOH-06。
覆蓋 F02、F03、F04、V1-AT-004..008、V1-AT-050..052、UCV-AT-010、UCV-AT-012 的本卡範圍。

| 驗收項 | 基線與修訂 | 可重跑證據 |
| --- | --- | --- |
| server_scope | 原旅客入口未接商家工作。新增工作與渠道權威讀取，HTTP 前限定本輪文件 | [離線測試](../../../tests/full_v1/source_context/test_knowledge.py) 的模型越權、文件範圍及 [PG 測試](../../../tests/db/full_v1_source_context/test_knowledge.py) 的跨店／跨案 |
| evidence_link | 原入口僅回傳引用。新增 AI_RESPONSE 寫入與版本複核 | 同上兩檔的跨渠道引文與 PG evidence_link，另見 [跨渠道回歸](../../../tests/full_v1/acceptance/test_cross_channel_knowledge.py) |
| safe_fallback | 基線以 capability=False 呼叫正式 connector 會拋 CapabilityUnavailableError。修訂後回 UNKNOWN，HTTP 零次 | 離線 test_disabled_capability_is_unknown_without_http、惡意片段及 [既有回歸](../../../tests/full_v1/test_conversation_knowledge.py) |

候選 SHA、環境、命令及退出碼記錄於本卡 PR。PG16 由 hosted workflow 驗證。
本卡使用合成資料，模型、內容審核與供應商 HTTP 為測試替身。真實 RAGFlow、語音媒體、模型 session、供應商與端到端驗收留給 VOICE-E2E-TRAVEL-01。
