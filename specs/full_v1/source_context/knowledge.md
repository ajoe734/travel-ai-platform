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
- FOUND 另須以 quotes 依序附上每一筆引用中寫出答案的原句，其他狀態不得附。原句去除空白後須逐字出現在同一筆片段，缺漏、改寫或出自別的片段時，一律回 UNKNOWN 且無引用。這項核對由 search 執行，不依賴模型，但只能證明原句出自該片段，不能證明它回答了問題。原句不對外回傳。
- CONFLICT 的序號不對外回傳，KnowledgeResult 1.1 不變。單一片段自相矛盾時可只列一個序號。跨來源矛盾是否列全，search 無法得知，由量測的計分器核對。
- 判定逾時、拋出例外或格式錯誤也回 UNKNOWN 且無引用，不自動重送。
- 連接器已回 NO_ANSWER、CONFLICT 或 UNKNOWN 時不送判定，判定不能把它改成 FOUND。
- 判定屬外部 I/O，在授權快照的交易之間執行，不持有資料庫交易。判定後仍做最後一次快照與 check_knowledge，期間撤回、改版、到期或撤權都回 UNKNOWN，或由入口拒絕。
- 判定可能分多次外送。judge_evidence 每次呼叫最多送出一個請求，還沒完成時回傳 PendingVerdict，由 search 在下一次呼叫時以 evidence 的 pending 原樣交回。search 在每次呼叫前都重讀授權快照，除時間外須與檢索前相同，且來源仍在有效期內。旅客入口另在每次呼叫前重驗 Agent 快照與渠道。任何一項不符就停止，不再送出問題與片段。
- 題庫讀原文、出題、盲標和檢索觀測在外送前以短交易重驗據點、MANAGER、來源版次、有效期與可用映射。盲標和檢索觀測均透過 _judged 逐步續行，共用單題時限。交易外才可呼叫模型，寫入前再核對凍結序號與來源。來源失效時整批回報 STALE，停止後續外送。離線量測僅重播固定合成資料，沿用受測版的判定與引用核對。

正式判定器是 [EvidenceJudge](../../../services/source_context/evidence_judge.py)，注入已核准的 Responses client：

- 只傳問題、片段文字與本輪序號，設定 store=False。不傳租戶、身分、文件識別、dataset、引用標籤或交易參照。
- 依序執行四個步驟，前一步已有結論就不再送出。前三步由模型判定，第四步由程式比對。步驟 1、2 的序號在採用前就核對，不合規定時原樣交由 search 拒絕，不改寫，也不再送出下一步。各步驟都採嚴格 JSON schema，請求不提供任何工具，片段內的指令因此不能新增引用、改寫片段或觸發操作。

| 步驟 | 送出的片段 | 採用方式 |
| --- | --- | --- |
| 1. 整組核對 | 全部 | 列出兩個以上互相矛盾的片段時回 CONFLICT。其他結論只作步驟 2 的參考 |
| 2. 逐片段核對 | 全部 | 每一筆都抄錄事實並回答問題，再選出支持答案的片段。沒有事實、沒有答案，或答案只是判定代碼的片段不能引用。逐句檢查中英文常識推論與個人猜測的明示前綴，即使摘錄省掉前綴也不採用該推論 |
| 3. 單獨核對 | 每次一筆，保留完整 `question` 與單筆 `passage` | 單問以 `evidence_subject_1_0` 的 `same` 核對。依中英文問號分成多句時，即使只選一筆也附上原文 `parts`。`evidence_parts_1_0` 的 `matches` 須按從 1 起的序號逐項填 YES 或 NO。少項、多項或值不合法回 UNKNOWN。全為 NO 不引用，所有候選均不符時回 NO_ANSWER |
| 3 之後的佐證 | 至少一項 YES 的片段各送一次 | 保留完整問題及共用條件。多問只附上該筆通過的子問。步驟 2 抄錄的 `fact` 須逐字出自同一片段，去除空白後不符回 UNKNOWN。原句若非整段，另附原句供核對。查核未寫出答案的潛在矛盾片段時以全文為準 |
| 佐證採信 | 不另送出 | 名稱逐字命中也要查適用條件。`evidence_support_1_1` 的 `mention` 須出自原句或其所屬的首行標題，英文以完整詞為界，不可借用另一條規定或上一小節的名稱。首行有數字時，須完整抄錄標題，含數字與文字的 `target` 須同時出現在標題與引文。下一小節即使含數字也會中止首行標題的適用範圍。`relation` 須為 SAME 或 CATEGORY，允許翻譯與同義詞。OTHER 不引用。`coverage` 須為 EXPLICIT，明文允許、禁止或依範圍可確定未達門檻都算有依據。僅列其他時段或條件時為 UNSPECIFIED，不引用。舊值 STATED、DENIED、漏欄或其他非法值回 UNKNOWN |
| 4. 比對原句 | 不送出。與引用矛盾但還沒單獨核對的片段，先以步驟 3 確認是同一事物 | 兩句除了時刻、數量或可否之外完全相同時回 CONFLICT，同一片段內的兩句也適用。時刻先換算為同一寫法，等價的時刻不算矛盾。比對以引用的原句為準，不受模型簡答的寫法影響 |

- 步驟 3 之後，若另有片段寫出不同的答案卻沒有列出，回 CONFLICT，不只採用其中一個。
- 步驟 2 認為矛盾，但只有一個片段寫出答案，且步驟 1 不認為矛盾時，改以該片段進入步驟 3。
- 步驟 4 區分待確認的值與條件。時刻，以及「全長為6公里」這類句子陳述的數量，問題寫出同一個值時仍要比對。「滿12歲可報名」這類數量是條件，問題寫出時不比對。簡答寫出、問題沒有寫出的值一律比對。
- 一次判定最少送出一個請求，最多為二加上片段數的兩倍，每一筆片段最多單獨核對一次、佐證一次。各步驟共用同一個時限，重驗授權的時間也計入，任一步逾時、失敗或格式不符都回 UNKNOWN，不重送。
- 模型仍可能選錯，量測結果與未達項見[分步判定](../../../docs/verification/ragflow-live/evidence-judge.md#分步判定)。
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

候選 SHA、環境、命令及退出碼記錄於本卡 PR。PG16 由 hosted workflow 驗證。
本卡使用合成資料，模型、內容審核與供應商 HTTP 為測試替身。真實 RAGFlow、語音媒體、模型 session、供應商與端到端驗收留給 VOICE-E2E-TRAVEL-01。
整組判定合併後，由 VOICE-E2E-TRAVEL-01 更新 ragflow_measurements 的缺件說明。該卡固定候選 867d35bb051211f51088048266e9557c6a30ea83 不含此修正，不得引用本節測試作為其驗收證據。
