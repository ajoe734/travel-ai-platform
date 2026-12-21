# 旅行平台專案 · Travel AI Platform

旅行社與旅遊商家的 AI 營運助理：讀取既有資料、理解店家與渠道差異，使用原系統完成文字／語音客服、經營改善及跨平台工作，確認結果並追蹤後續。

**目前交付方式：先寫完整規格，交給 Google 工具完成介面設計。** 完整第一版同時涵蓋旅行社、住宿、交通、體驗、票券及旅遊服務；原系統維護商品與交易資料，技術不限定 RAG 或 Graph。

## 給 Google 設計工具的入口

1. [完整第一版設計規格](docs/ux/google-design-specification.md)：可單獨提供給工具，包含產品目的、使用者、23組畫面需求、16條旅程、示例資料、60項業務情境及交付要求。
2. [設計交付與審查表](docs/ux/google-design-review.md)：回填實際設計連結、畫面與狀態覆蓋及未完缺口。
3. [規格先行的決策](docs/adr/0005-specification-first-google-design.md)：業務行為固定，視覺、布局、導航及元件由 Google 工具設計；既有原型為參考。

請提供完整規格內容或檔案給實際使用的工具，不預設工具可自動讀取 repository。單次輸入受限時可依章節提供，所有第一版需求仍需完成。現在尚未有本輪 Google 設計成果，不能把舊 HTML 當作工具已完成的輸出。

## 產品與工程依據

- [目前有效決策](docs/project/current-decisions.md)
- [完整產品與工作規格](docs/architecture/travel-ai-operating-heart/12-first-release-complete-system.md)
- [完整第一版驗收與歷次交付](docs/architecture/travel-ai-operating-heart/14-full-v1-acceptance.md)
- [OSS 優先選型與重用原則](docs/architecture/travel-ai-operating-heart/15-oss-first-architecture.md)，工程交付見 [OSS-01 與 OSS-02](docs/collaboration/backlog.md#oss-01)
- [完整第一版 OSS 選用與整合規格](docs/architecture/travel-ai-operating-heart/16-oss-adoption-and-integration.md)：現有程式證據、重用分工與接續工程
- [完整文件索引](docs/README.md)、[開發任務](docs/collaboration/backlog.md)、[AGENTS.md](AGENTS.md)

## 歷史與行為參考

[前一輪互動摘要](docs/architecture/travel-ai-operating-heart/13-full-v1-uiux.md)、[Full V1 示例原型說明](prototypes/merchant-assistant/full-v1/README.md)及[UX歷史版本](docs/ux/README.md)保留供追溯。既有HTML的色碼、欄數、尺寸與導航不作為本次視覺定稿。

所有既有原型使用模擬資料及操作，未接正式電話、OTA、PMS或支付。下載自包含HTML後可在瀏覽器檢閱；GitHub檔案頁只顯示原始碼。既有檢查紀錄不代表本輪Google工具產出或正式整合通過。

## 文件與既有原型檢查

    python3 scripts/validate_repository.py
    node tests/prototype-regression.cjs

文件檢查、原型模擬、供應商測試與正式部署各自記錄。最新規格工作沒有變更HTML或後端實作。


## DRTS 語音與 RAG 重用決策

旅行平台語音客服以 DRTS voice runtime／PBX／native voice／handoff 作為重用來源；店家知識檢索以 RAGFlow 為第一優先成熟 RAG 引擎，不自行開發完整檢索 pipeline。完整程式盤點、目前進度與待驗收工作見 [跨專案重用與進度複核](docs/architecture/travel-ai-operating-heart/17-cross-project-reuse-and-progress-audit.md) 與 [ADR 0008](docs/adr/0008-drts-voice-and-ragflow-adoption.md)。


## 統一文字與語音客服

文字與語音是同一客服系統的兩種渠道，共用 Conversation Thread、Case／Work、Agent、知識搜尋、授權、交易結果與人工接手。完整架構見 [第 18 章](docs/architecture/travel-ai-operating-heart/18-unified-text-voice-conversation-architecture.md)，工程拆解見 [UCV-01～12 Tasks](docs/collaboration/unified-conversation-implementation-tasks.md)，決策見 [ADR 0009](docs/adr/0009-unified-text-voice-conversation.md)。
