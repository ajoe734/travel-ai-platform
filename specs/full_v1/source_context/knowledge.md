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
檢索取得片段不代表問題有答案。連接器回 FOUND 後，search 以 judge_evidence 核對整組片段與問題，回傳 EvidenceVerdict：

| 判定 | 意義 | 引用 |
| --- | --- | --- |
| FOUND | 片段寫出答案，且沒有互相矛盾 | 只保留 supports 指出的引用，至少一筆，順序與檢索相同 |
| NO_ANSWER | 片段沒有寫出答案，包含只有主題相近 | 清空 |
| CONFLICT | 片段在相同條件下給出互相矛盾的答案。supports 列出每一個互相矛盾的片段，只供核對判定 | 清空 |
| UNKNOWN | 無法可靠判斷 | 清空 |

- supports 是本輪引用的序號，從 1 起算。FOUND 與 CONFLICT 必附，NO_ANSWER 與 UNKNOWN 不得附。空清單、序號不存在、重複或型別不符，一律回 UNKNOWN 且無引用。
- CONFLICT 的序號不對外回傳，KnowledgeResult 1.1 不變。單一片段自相矛盾時可只列一個序號。跨來源矛盾是否列全，search 無法得知，由量測的計分器核對。
- 判定逾時、拋出例外或格式錯誤也回 UNKNOWN 且無引用，不自動重送。
- 連接器已回 NO_ANSWER、CONFLICT 或 UNKNOWN 時不送判定，判定不能把它改成 FOUND。
- 判定屬外部 I/O，在兩次授權快照的交易之間執行，不持有資料庫交易。旅客入口在送出片段前再核對一次渠道、grant 與來源。判定後仍做第二次快照與 check_knowledge，期間撤回、改版、到期或撤權都回 UNKNOWN，或由入口拒絕。

正式判定器是 [EvidenceJudge](../../../services/source_context/evidence_judge.py)，注入已核准的 Responses client：

- 只傳問題、片段文字與本輪序號，設定 store=False。不傳租戶、身分、文件識別、dataset、引用標籤或交易參照。
- 輸出採嚴格 JSON schema。模型先在 reviews 逐一核對本輪片段，fact 抄錄與問題有關的事實，answer 只依該事實回答，再填狀態與序號。reviews 只供程式核對，不對外回傳。
- 模型的結論須與 reviews 一致，否則不採用。FOUND 的每一筆引用都須有出自同一片段的事實與答案，判定代碼不算答案。沒有任何答案時回 NO_ANSWER。兩筆答案只有數值或是非不同時改判 CONFLICT，另有不同的答案卻沒有列出時回 UNKNOWN。CONFLICT 列出的片段須有事實。模型判為 NO_ANSWER 時不改成有答案。
- 請求不提供任何工具，所以片段內的指令不能新增引用、改寫片段或觸發操作。模型若把指令寫成一般答案，仍可能引用該片段。
- 上述核對只能確認事實的出處與答案之間的差異，不能證明答案正確。同一問題的不同部分若只有數值不同，例如成人與兒童票價都只寫金額，會被視為矛盾而不回答。實測與限制見[版本 L](../../../docs/verification/ragflow-live/evidence-judge.md#版本-l-與保留集規則)。
- timeout_seconds 沒有預設值，由組裝端明確設定，文字渠道以此為上限。語音另受 deadline_ms 限制，見 [Voice Gateway 邊界規格 5.3](../../../docs/sd/voice-gateway-boundary.md#53-deadline_ms-的實際作用)。

**判定品質尚未以正式核准的模型量測。** 以合成語料與開放權重模型的結果見[判定品質實測](../../../docs/verification/ragflow-live/evidence-judge.md)。該結果與使用假 client 的離線、PG 測試都不得登錄為 ragflow_measurements。三項回答品質門檻（引用正確率、無答案拒答率、衝突辨識率）仍待核准。

文字入口對 NO_ANSWER、CONFLICT、UNKNOWN 如實回傳狀態，不寫入 AI_RESPONSE。語音 gateway 原樣傳回同一份結果。
能力停用、超時、隔離異常、授權或版本漂移回 UNKNOWN 且無引用。呼叫端可依政策轉人工。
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
| 整組判定（VOICE-E2E-TRAVEL-01-DEV-42） | 原內容審核只能准許或拒絕，無答案與衝突都成為 UNKNOWN，准許時保留全部引用。改為回傳狀態與支持答案的引用 | [判定器](../../../tests/full_v1/source_context/test_evidence_judge.py)、[判定驗證與判定期間變更](../../../tests/full_v1/test_conversation_knowledge.py)、[文字與語音一致](../../../tests/full_v1/acceptance/test_cross_channel_knowledge.py)、[HTTP 與 PG](../../../tests/db/full_v1_application/test_thread_knowledge.py) |
| 衝突片段序號（VOICE-E2E-TRAVEL-01-DEV-59） | 原 CONFLICT 只回狀態，附序號會被拒收，衝突辨識率依正式定義必為 0。改為必附互相矛盾的片段序號，對外仍無引用 | 同上各檔，另有[商家工作](../../../tests/db/full_v1_source_context/test_knowledge.py)、[語音 gateway](../../../tests/full_v1/voice/test_travel_gateway.py) 與[實測](../../../docs/verification/ragflow-live/evidence-judge.md#衝突片段序號voice-e2e-travel-01-dev-59) |
| 結論須有佐證（FV1-RAG-ANSWER-QUALITY） | 原判定只檢查序號格式，沒有佐證的合法序號也會成為引用，條件題則常被誤拒。改為逐片段核對，結論與核對內容不符時不採用 | [判定器](../../../tests/full_v1/source_context/test_evidence_judge.py)的 test_verdict_needs_matching_evidence、[文字與語音](../../../tests/full_v1/acceptance/test_cross_channel_knowledge.py)的 test_unsupported_verdicts_never_become_answers |

候選 SHA、環境、命令及退出碼記錄於本卡 PR。PG16 由 hosted workflow 驗證。
本卡使用合成資料，模型、內容審核與供應商 HTTP 為測試替身。真實 RAGFlow、語音媒體、模型 session、供應商與端到端驗收留給 VOICE-E2E-TRAVEL-01。
整組判定合併後，由 VOICE-E2E-TRAVEL-01 更新 ragflow_measurements 的缺件說明。該卡固定候選 867d35bb051211f51088048266e9557c6a30ea83 不含此修正，不得引用本節測試作為其驗收證據。
