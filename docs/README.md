# 旅行平台工程文件索引

## 完整第一版設計入口

- [給Google工具的完整設計規格](ux/google-design-specification.md)：目前設計交付的主入口。
- [設計交付與審查表](ux/google-design-review.md)：需求映射及未完成狀態。
- [產品與工作規格](architecture/travel-ai-operating-heart/12-first-release-complete-system.md)
- [業務驗收與歷次交付](architecture/travel-ai-operating-heart/14-full-v1-acceptance.md)
- [OSS 優先選型與重用原則](architecture/travel-ai-operating-heart/15-oss-first-architecture.md)，工程交付見 [OSS-01 與 OSS-02](collaboration/backlog.md#oss-01)

從[目前決策](project/current-decisions.md)開始，再閱讀原始規格與本次 SD 補充。開發執行方式見 [HerdR 交接](collaboration/herdr-handoff.md)。

| 文件群 | 入口 | 內容與版本 |
|---|---|---|
| 產品與執行角色 | [需求索引](requirements/README.md) | v1.0、v1.1 原始 Word／PDF及全文 |
| 系統分析 | [SA 索引](sa/README.md) | SA-v1.0 原始 Word／PDF、完整文字及附件取得狀態 |
| 後續設計 | [SD 索引](sd/README.md) | Work、執行、授權、查核、退款及 Credit 補充 |
| **AI Operating Heart 完整設計** | [設計總覽](architecture/travel-ai-operating-heart/README.md) | 完整第一版功能、來源差異、文字與語音、工作執行、經營與必要維運；未確認延伸構想另列歷史 |
| 設計決策 | [ADR 目錄](adr/) | 跨版本對齊與取捨 |
| 使用者互動 | [UX 索引](ux/README.md) | Google設計規格與交付；既有UX原稿及原型保留歷史 |
| 舊版介面 | [UX 1.0 歸檔](archive/ux-v1/README.md) | 歷史線框圖、合訂版、原始原型 |
| 既有研究 | [研究索引](research/README.md) | 既有研究主報告文字轉存 |
| 工程契約 | [取得狀態](../specs/README.md) | 區分主文摘要與尚未取得的獨立機器契約 |
| 開發協作 | [交接](collaboration/herdr-handoff.md)、[任務](collaboration/backlog.md) | 開始方式、分工、依賴及驗收 |
| 部署與營運 | [Ops 索引](ops/README.md) | 資料庫基線、觀測、復原與驗收對照 |
| 原檔來源 | [匯入紀錄](provenance/README.md) | 原始檔、SHA-256、抽文檢查及缺少附件 |
| 驗證 | [驗證說明](verification/README.md) | 原型檢查、實際執行範圍及未測試事項 |

## 正確使用這份文件包

原始規格是需求來源；研究報告是設計歷史；SD 與 AI Operating Heart 文件是後續工程設計，均不表示程式或第三方整合已完成。可操作 HTML 仍可能是本機模擬；請看各文件的狀態標示。

AI Operating Heart與本輪Google交付規格均屬後續設計。原始SA／SD保留來源身分；需求差異依目前決策及ADR對齊，實作前須完成契約映射與驗收。最新使用者要求規格先行，舊HTML及視覺值不作定稿，也不代表Google工具已產出。


- [DRTS 語音重用與 RAGFlow 進度複核](architecture/travel-ai-operating-heart/17-cross-project-reuse-and-progress-audit.md)：跨專案程式盤點、RAG 引擎缺口、PR/CI 狀態及接續任務。

- [統一文字與語音客服架構](architecture/travel-ai-operating-heart/18-unified-text-voice-conversation-architecture.md)：跨渠道共用對話、案件、工作、Agent、RAG、授權及真人接手。
- [統一對話實作 Tasks](collaboration/unified-conversation-implementation-tasks.md)：UCV-01～12 工程拆解、依賴、驗收及 Supervisor 派工規則。
