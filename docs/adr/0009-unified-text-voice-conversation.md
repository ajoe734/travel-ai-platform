# ADR 0009：文字與語音共用統一對話、工作及控制權

日期：2026-12-20。狀態：Full V1 架構決策，待實作驗證。

## 背景

Full V1 同時要求多渠道文字客服與語音客服。Travel 已有 Case／Work／Execution、voice session、授權及 handoff 的部分業務程式；DRTS 提供可重用的 voice media/runtime 架構。若文字與語音各自維護 Agent、conversation、knowledge、booking draft、authorization 與 handoff，會造成重複交易、跨渠道 context 遺失及 AI/真人競爭回覆。

## 決策

1. 文字與語音是同一客服系統的 channel adapters，使用同一 canonical Conversation Thread、Case／Work／Execution、identity scope、Agent orchestration、Travel tool catalog、knowledge.search、authorization、operation receipts。
2. Conversation Thread 是跨渠道互動聚合，不取代 Case；Case 是業務案件，Work／Execution 是可獨立接續的責任／操作。
3. 各渠道保留 channel-specific message/session/provider identifiers、media、delivery receipts、recording consent；以內部 conversation_id 及已驗證 identity link 聚合。
4. 不得只因電話號碼、Email、姓名相同就自動合併身份。跨渠道私人資料存取需可信身份驗證或明確 link challenge。
5. DRTS Voice Gateway 負責語音媒體、native voice、PBX/SIP/WebRTC、barge-in、recording 與 voice handoff；Travel 只提供旅遊業 domain tool adapter。不得複製 DRTS taxi domain。
6. 文字與語音使用同一 knowledge.search tool；RAGFlow 只回 retrieval evidence，不作第二個客服 Agent。
7. Thread reply owner 與 Case/Work execution owner 的範圍需分開定義並協調。owner epoch/lease 變更後，舊 AI response/tool proposal 必須失效；真人實際接手後 AI 不可競爭回覆。
8. 所有渠道事件使用統一 event envelope、idempotency、sequence、causation/correlation；同一 mutation 只允許一個提交權威。PENDING/UNKNOWN 先查原 operation。
9. Transcript、recording、consent、identity verification、transaction confirmation 各自獨立保存及授權，不得混為同一證據。
10. 優先擴充既有 Case／Voice／Work／outbox/inbox repositories；任何新增 Thread/event schema 先完成 caller/data/RLS inventory，不建立與既有資料重複的主檔。

## 後果

- 必須新增跨渠道 thread/event、identity link、owner lease、delivery 與 timeline 的設計及實作。
- 原 ENG-03/05/06/10、AOH-02/03/06/08/10、DRTS-VOICE-REUSE-01、RAG-VOICE-TOOL-01 需按本 ADR 對齊；不能另開第二套任務板。
- 第一版驗收需增加跨渠道延續、錯誤身份合併、舊 response fencing、人工接手與交還、跨渠道 operation 去重案例。
- 本 ADR 不代表資料庫 migration、Voice Gateway、真實渠道或 RAGFlow 已部署；正式完成需以同一 release SHA 的 E2E 證據判定。
