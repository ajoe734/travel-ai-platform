# 目前產品與工程基線

2026-12-16 整理 Full V1 基線。產品責任、設計輸入、工程選型和驗收各有對應文件。Google 工具依規格提出介面設計。

## 產品目的與範圍

服務旅行社與旅遊商家，涵蓋住宿、交通、體驗、票券及旅遊服務；整合OTA與自有渠道，完成文字／語音AI客服、Revenue／Profit／Operations／Customer經營優化及減少多平台作業。已知資料、能力與有效授權足夠時自行推進，必要時才找人。

原來源維護商品、即時價格、庫存、訂單、支付及核銷。平台讀取與理解差異，保存來源、適用記憶、工作與結果；不重建完整商品規格或交易主檔。RAG、Graph、直接讀取及其他方法都可以，沒有指定必須使用的儲存技術。

## 目前有效設計與分工

1. [Google設計工具完整規格](../ux/google-design-specification.md)：唯一工具交付入口，23組畫面需求、16條旅程、必要狀態、樣本與交付規則。
2. [設計交付與審查](../ux/google-design-review.md)：工具產出、覆蓋及未完狀態；尚無本輪Google設計成果。
3. [第一版完整系統](../architecture/travel-ai-operating-heart/12-first-release-complete-system.md)：產品能力與完成責任。
4. [業務驗收與歷次交付](../architecture/travel-ai-operating-heart/14-full-v1-acceptance.md)：60項正式情境、證據與實際狀態。
5. [規格先行決策](../adr/0005-specification-first-google-design.md)、[產品設計決策](../architecture/travel-ai-operating-heart/0001-design-basis.md)：最新要求、相容與取捨。
6. [OSS 優先選型與重用原則](../architecture/travel-ai-operating-heart/15-oss-first-architecture.md) 規定如何選擇技術。先盤點既有能力，再評估整合、採用或購買。自建通用基礎設施須有 ADR。候選清單不代表已核准採用，也不擴大產品範圍。具體分工見 [OSS 選用與整合](../architecture/travel-ai-operating-heart/16-oss-adoption-and-integration.md)；[ADR 0007](../adr/0007-oss-reuse-boundaries.md) 提出以逐項證據取代任意總分門檻，沿用既有清冊及業務程式。

業務規則、資料來源責任、授權、結果語意及完整範圍保持；視覺、布局、導航、頁面組合與元件交由Google工具提出。四個領域是任務分組，UI-01～23是需求索引，不是指定頁數。[前一輪互動摘要](../architecture/travel-ai-operating-heart/13-full-v1-uiux.md)及既有原型為參考，其色碼、欄寬和布局不作為定稿。

## 已校正的安排

旅行社與五類服務同屬第一版；民宿是示例。已有有效政策及必要旅客同意的標準改退可以自動完成，不一律逐次批准。未知結果先查核而非立即重做或交人。對話／語音同意可由可信流程驗證並綁定版本，OAuth不能代替交易同意。先前跨產業自我商業演化、客製程式工廠與IP產品化並非使用者已確認的本版需求。

## 延續的不變條件

- Case是接單／營運案件，Complaint是客訴；Conversation、Work、ExecutionTask／Attempt與Order分開。
- 正式價格、名額、付款及退款由指定來源核對；知識檢索不自行產生正式交易事實。
- 執行層獨立檢查身分、租戶、資源、權限、政策、版本、期限、必要同意及工作所有權。
- 相同業務操作使用穩定識別；UNKNOWN先查核，PENDING表示已知外部流程尚未完成。
- 交易結果、完成證據、通知送達與客訴結案各自記錄；通知若屬完成條件，未送達不能結案。
- 人接手取得控制權；交還重新查回來源，不重做已完成動作。
- 新條件不改寫舊單承諾；個案記憶不自動外溢為全店或其他租戶規則。
- 成本、用量、工時及改善結果有資料口徑；未知不是零，預測不是已驗證收益。

## 來源與版本

原始規劃、SA、UX與執行角色規格保留歷史身分；既有SD延續工作、授權、外部結果、退款與隔離語意。本次要求擴充較窄的歷史先行案例，不覆寫originals。來源檔與缺失附件以[來源紀錄](../provenance/README.md)為準。

[開發任務](../collaboration/backlog.md)已恢復ENG-01～ENG-12全文並增補Full V1工作。它們是工程責任與驗收，不是已完成清單。任務登錄與編排設定沒有因新增設計而自動更改。

## 實作狀態

前一輪已有詳細設計與模擬原型；本輪改為規格先行的Google設計交付，未新增UI畫面、未呼叫Google產圖或產生介面。這些文件不代表正式後端、資料庫、電話、OTA、支付整合或production部署完成。每項聲稱完成需有相應環境與結果證據。後續工程必須將SA／SD／API／事件對齊後實作；不能從研究報告或HTML成功訊息反推實際能力。


## 2026-12-18 新增：跨專案重用與成熟 RAG

- 旅行平台語音不重新開發 transport/runtime；以 DRTS voice-media-worker、native duplex、PBX、recording、handoff 等為重用來源，先完成固定 SHA 的模組與依賴盤點，再抽 shared package 或 Voice Gateway service。Travel 自己提供旅遊業 domain adapter，不複製 DRTS taxi domain。
- 店家知識檢索以 RAGFlow 為第一優先成熟 RAG 引擎；不自行開發 production chunking／embedding／hybrid retrieval／reranking。Travel 保留租戶、渠道、用途、來源權威、有效期及授權；RAGFlow 只回 evidence。
- 文字與語音共用同一 knowledge.search tool 與 Travel domain tools；不另起第二個客服 LLM。即時價格、庫存、訂單、付款與退款仍查正式系統。
- DRTS 與 Travel 的目前程式／PR／CI／未完成項目見 [17 跨專案重用與進度複核](../architecture/travel-ai-operating-heart/17-cross-project-reuse-and-progress-audit.md)。


## 2026-12-20 新增：文字與語音統一對話

文字客服與語音客服不是兩套 Agent，而是同一客服系統的 channel adapters。共用 canonical Conversation Thread、Case／Work／Execution、旅客身份與授權、Travel tool catalog、knowledge.search、operation receipts 及人工接手控制權。各渠道保留自己的 provider message/session/media/delivery 狀態。

Conversation Thread 是跨渠道互動聚合，不取代 Case；電話掛斷不結束未完成 Work。跨渠道身份只能以已驗證 account/link/grant 關聯，電話號碼、Email、姓名不能單獨合併。Thread owner 與 Case/Work execution owner 需協調，owner epoch 改變後舊 AI response/tool proposal 失效。

語音媒體與 Voice Gateway 優先重用 DRTS；Travel 提供自己的 domain adapter。文字與語音共用 RAGFlow retrieval tool，不建立第二個客服 LLM。完整設計見 [第 18 章](../architecture/travel-ai-operating-heart/18-unified-text-voice-conversation-architecture.md)、[ADR 0009](../adr/0009-unified-text-voice-conversation.md)；工程拆解見 [UCV-01～12 Tasks](../collaboration/unified-conversation-implementation-tasks.md)。
