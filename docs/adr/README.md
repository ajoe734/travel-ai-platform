# 架構決策紀錄

這些 ADR 是跨版本與後續工程設計紀錄。各項狀態與採用條件以原文為準。列入索引不代表已完成遷移，也不替商家核准金額或外部操作權。

| ADR | 決策 |
|---|---|
| [0001 領域命名與相容](0001-case-work-execution.md) | 保留 Case 與 Complaint，新增 Work，ExecutionTask 沿用穩定操作語意 |
| [0002 外部結果與證據](0002-external-results-and-evidence.md) | 能力、執行結果與業務狀態分開；PENDING 不壓成 UNKNOWN；完成需正式證據 |
| [0003 不可變授權與金額保留](0003-immutable-approval-and-reservations.md) | 批准內容不可改、撤回追加、授權只綁同一根操作；UNKNOWN 不釋放保留 |
| [0004 AI Operating Heart 設計基準](../architecture/travel-ai-operating-heart/0001-design-basis.md) | 完整第一版、既有來源責任、技術中立、有效授權內自動化與必要人工接續 |
| [0005 規格先行與 Google 設計交付](0005-specification-first-google-design.md) | 詳細業務與互動規格固定；視覺、布局、導航及元件交由Google工具，舊原型為參考 |
| [0006 Full V1 通用依賴的採用與退出](0006-full-v1-dependency-selection.md) | 提出供審查，記錄既有能力、候選方案、證據缺口與退出條件，候選尚未核准 |
| [0007 Canonical inbound conversation projection](0007-canonical-inbound-conversation-projection.md) | 已驗證文字／語音來源事件以一份 inbox capture 原子投影為 ConversationEvent、排序與 outbox，避免雙重收件與重播歧義 |

變更 ADR 時，應列影響的欄位、命令、事件、驗收與相容策略；同一 PR 同步 SD，不以新名字另外建立第二套相同 domain。

