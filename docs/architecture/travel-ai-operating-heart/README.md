# 旅行平台 AI 營運助理：第一版完整系統

設計基準：Full V1｜2026-12-15。依最新使用者要求，第一版完整涵蓋旅行社與旅遊商家、住宿／交通／體驗／票券／旅遊服務，及文字與語音AI客服、經營優化、多平台作業。

## 目前有效設計

最新交付方式是先詳細編寫規格，再交給Google工具完成視覺與互動設計。本輪不直接畫UI，舊HTML不作為指定布局或工具已完成的成果。

| 文件 | 用途 |
| --- | --- |
| [Google工具完整設計規格](../../ux/google-design-specification.md) | 單一工具輸入：23組畫面、16條旅程、示例、必要狀態與交付要求 |
| [設計交付與審查](../../ux/google-design-review.md) | 實際Google成果映射與未完狀態；目前尚未產出 |
| [第一版完整系統](12-first-release-complete-system.md) | 12組功能、全工作流程、來源與授權、經營與維運責任 |
| [OSS 優先選型](15-oss-first-architecture.md) | 先查既有能力，再比較整合、採用、購買與自建。採用前須查證版本、授權、安全、維護狀態及運維成本，工作見 [OSS-01 與 OSS-02](../../collaboration/backlog.md#oss-01) |
| [OSS 選用與整合規格](16-oss-adoption-and-integration.md) | 固定基線盤點、有限候選、十二功能群分工、接入責任、驗證與退出方式；接續既有 PR #24 |
| [前一輪互動摘要](13-full-v1-uiux.md) | 歷史行為參考；其布局與視覺值不限制Google新設計 |
| [驗收與交付](14-full-v1-acceptance.md) | 全部功能完成條件、案例、環境與證據分層 |
| [設計決策](0001-design-basis.md) | 本次要求與舊稿差異、技術中立與原系統責任 |
| [前一輪示例原型](../../../prototypes/merchant-assistant/full-v1/index.html) | 虛構資料的行為參考；非視覺定稿，非Google產出，無正式外部交易 |

## 產品責任

平台讀取既有資料，理解各店、方案、渠道、供應及成交條件差異，保存適用記憶，使用可用工具完成工作，查回結果並追蹤後續。正式商品、庫存、價格、訂單、支付及核銷仍由指定來源負責。技術可以組合直接讀取、搜尋、RAG、關係圖或其他方法。

有效商家政策、必要旅客同意、操作權限與資料條件足夠時，日常工作自行完成；包括標準改期與退款。需要新決策、必要資料缺失、無操作能力或旅客要求時才找人。未知結果先自動查核，不直接重送，也不一律丟給人。

工程依賴可以分批完成，整個第一版的驗收範圍不能縮成單一業態、唯讀看板或一條接單流程。民宿只是代表案例之一。

## 其他設計文件的用途

01～07、09～11保留作分題參考；若敘述與最新完整第一版基線或Google交付方式衝突，依目前決策及ADR對齊。08保留先前的能力產品化延伸構想，未列入使用者已確認需求；不應據此擴張第一版工程。

- [產品範圍](01-product-scope-and-layers.md)、[導入](02-guided-onboarding.md)、[營運互動](03-operating-experience.md)
- [來源與理解](04-context-and-evidence.md)、[執行與接手](05-execution-and-human-control.md)、[工具維護](06-tool-learning-and-governance.md)
- [經營與費用](07-opportunity-economics-pricing.md)、[先前延伸構想](08-capability-evolution.md)
- [契約對照](09-contracts-and-event-catalog.md)、[完整驗收要求](10-roadmap-and-acceptance.md)、[代表情境](11-end-to-end-reference-scenarios.md)

前一輪交付詳細系統設計與模擬原型；本輪新增供Google工具設計的文字規格。Google產出、設計審查及正式API、資料庫、電話、OTA、支付或生產環境均須有各自證據；實際驗證依交付紀錄。

- [跨專案重用與完整進度複核](17-cross-project-reuse-and-progress-audit.md)：DRTS 語音 runtime 重用、RAGFlow、Travel／DRTS 實際進度及後續工作。
- [ADR 0008](../../adr/0008-drts-voice-and-ragflow-adoption.md)：正式記錄 DRTS 語音與成熟 RAG 引擎的採用方向。

- [統一文字與語音客服架構](18-unified-text-voice-conversation-architecture.md)：共用 Conversation Thread、Case／Work、Agent、知識搜尋、授權、跨渠道身份及真人接手。
- [統一對話工程 Tasks](../../collaboration/unified-conversation-implementation-tasks.md)：UCV-01～12 的依賴、交付、write scope、測試與 Definition of Done。
