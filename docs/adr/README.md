# 架構決策紀錄

這些 ADR 是跨版本與後續工程設計紀錄。狀態為「補充設計，待實作驗收」，不是對既有系統已完成遷移的聲明，也不替商家核准金額或外部操作權。

| ADR | 決策 |
|---|---|
| [0001 領域命名與相容](0001-case-work-execution.md) | 保留 Case 與 Complaint，新增 Work，ExecutionTask 沿用穩定操作語意 |
| [0002 外部結果與證據](0002-external-results-and-evidence.md) | 能力、執行結果與業務狀態分開；PENDING 不壓成 UNKNOWN；完成需正式證據 |
| [0003 不可變授權與金額保留](0003-immutable-approval-and-reservations.md) | 批准內容不可改、撤回追加、授權只綁同一根操作；UNKNOWN 不釋放保留 |
| [0004 AI Operating Heart 設計基準](../architecture/travel-ai-operating-heart/0001-design-basis.md) | 完整第一版、既有來源責任、技術中立、有效授權內自動化與必要人工接續 |
| [0005 規格先行與 Google 設計交付](0005-specification-first-google-design.md) | 詳細業務與互動規格固定；視覺、布局、導航及元件交由Google工具，舊原型為參考 |
| [0007 OSS 重用邊界](0007-oss-reuse-boundaries.md) | 接續既有盤點，保留完整功能與必要業務程式；用具體證據選用少量合適元件 |

變更 ADR 時，應列影響的欄位、命令、事件、驗收與相容策略；同一 PR 同步 SD，不以新名字另外建立第二套相同 domain。

| [0008 DRTS 語音重用與 RAGFlow](0008-drts-voice-and-ragflow-adoption.md) | 以 DRTS Voice Gateway 作重用來源，RAGFlow 作首選 RAG 引擎，Travel 保留 domain adapter 與租戶授權 |
| [0009 統一文字與語音對話](0009-unified-text-voice-conversation.md) | 同一 Thread／Case／Work／Agent／tools，跨渠道身份驗證、owner lease、人工接手及事件一致性 |